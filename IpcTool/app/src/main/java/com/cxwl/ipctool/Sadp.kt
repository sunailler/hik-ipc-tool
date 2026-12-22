package com.cxwl.ipctool

import android.content.Context
import android.net.wifi.WifiManager
import java.net.DatagramPacket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.MulticastSocket
import java.net.NetworkInterface
import java.util.UUID

/** 一台设备 */
data class IpcDevice(
    val mac: String,
    var model: String = "",
    var sn: String = "",
    var ip: String = "",
    var mask: String = "",
    var gw: String = "",
    var httpPort: Int = 80,
    var fw: String = "",
    var dhcp: Boolean = false,
    var activated: Boolean = true,
    var result: String = ""
)

/**
 * 海康 SADP 发现（v0.2）
 *
 * 三个关键点：
 *  1. 用**临时端口**收发，不占 37020 —— 设备的回复是发回源端口的，
 *     所以不必和 SADPTool 抢端口，也不会因为端口被占而收不全。
 *  2. socket 绑到指定网卡，多网卡 / VPN 时单播才从正确出口出去。
 *  3. `inquiry` 和 `inquiry_v32` 两种探测包都发 —— 部分老固件只认后者，
 *     这是“能 ping 通却搜不出来”的常见原因。
 */
class Sadp(private val ctx: Context) {

    companion object {
        const val MCAST = "239.255.255.250"
        const val BROADCAST = "255.255.255.255"
        const val PORT = 37020
        const val MAX_RANGE = 1024
    }

    @Volatile
    var running = false
        private set
    @Volatile
    private var stop = false
    private var mlock: WifiManager.MulticastLock? = null
    private var sock: MulticastSocket? = null

    fun stop() {
        stop = true
        running = false
    }

    fun close() {
        try {
            sock?.close()
        } catch (_: Exception) {
        }
        sock = null
        try {
            mlock?.release()
        } catch (_: Exception) {
        }
        mlock = null
    }

    // ------------------------------------------------------------ 网卡选择
    /** 挑一块能用的 IPv4 网卡：优先 192.168 / 10. / 172.x，其次任意非回环 */
    fun bestInterface(): InetAddress? {
        val cands = ArrayList<Pair<Int, InetAddress>>()
        try {
            for (nif in NetworkInterface.getNetworkInterfaces()) {
                if (!nif.isUp || nif.isLoopback) continue
                val name = nif.name.lowercase()
                if (name.startsWith("rmnet") || name.startsWith("tun") || name.startsWith("ppp")) continue
                for (addr in nif.inetAddresses) {
                    if (addr !is Inet4Address || addr.isLoopbackAddress) continue
                    val host = addr.hostAddress ?: continue
                    val score = when {
                        host.startsWith("192.168.") -> 100
                        host.startsWith("10.") -> 90
                        host.startsWith("172.") -> 80
                        else -> 10
                    } + if (name.startsWith("wlan")) 5 else 0
                    cands.add(score to addr)
                }
            }
        } catch (_: Exception) {
        }
        return cands.sortedByDescending { it.first }.firstOrNull()?.second
    }

    fun interfaceList(): List<String> {
        val out = ArrayList<String>()
        try {
            for (nif in NetworkInterface.getNetworkInterfaces()) {
                if (!nif.isUp || nif.isLoopback) continue
                for (addr in nif.inetAddresses) {
                    if (addr is Inet4Address && !addr.isLoopbackAddress) {
                        out.add(addr.hostAddress ?: continue)
                    }
                }
            }
        } catch (_: Exception) {
        }
        return out
    }

    // ------------------------------------------------------------ socket
    fun open(local: InetAddress? = null): MulticastSocket {
        val s = MulticastSocket(null)
        s.reuseAddress = true
        var bound = false
        if (local != null) {
            bound = runCatching { s.bind(InetSocketAddress(local, 0)) }.isSuccess
        }
        if (!bound) runCatching { s.bind(InetSocketAddress(0)) }
        runCatching { local?.let { s.networkInterface = NetworkInterface.getByInetAddress(it) } }
        runCatching { s.timeToLive = 4 }
        runCatching { s.broadcast = true }
        s.soTimeout = 200
        runCatching {
            val nif = local?.let { NetworkInterface.getByInetAddress(it) }
            s.joinGroup(InetSocketAddress(InetAddress.getByName(MCAST), PORT), nif)
        }
        try {
            val wm = ctx.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
            mlock = wm.createMulticastLock("sadp").also {
                it.setReferenceCounted(false)
                it.acquire()
            }
        } catch (_: Exception) {
        }
        return s
    }

    /** inquiry + inquiry_v32 两种探测包 */
    fun probes(): List<ByteArray> = listOf(
        ("<?xml version=\"1.0\" encoding=\"utf-8\"?>\r\n" +
                "<Probe><Uuid>${UUID.randomUUID().toString().uppercase()}</Uuid>" +
                "<Types>inquiry</Types></Probe>").toByteArray(),
        ("<?xml version=\"1.0\" encoding=\"utf-8\"?>\r\n" +
                "<Probe><Uuid>${UUID.randomUUID().toString().uppercase()}</Uuid>" +
                "<Types>inquiry_v32</Types></Probe>").toByteArray()
    )

    private fun drainOnce(s: MulticastSocket, onFound: (IpcDevice) -> Unit) {
        val buf = ByteArray(4096)
        try {
            val p = DatagramPacket(buf, buf.size)
            s.receive(p)
            val txt = String(p.data, 0, p.length, Charsets.UTF_8)
            parse(txt)?.let(onFound)
        } catch (_: java.net.SocketTimeoutException) {
        } catch (_: Exception) {
        }
    }

    /** 组播 + 广播搜索，seconds 秒 */
    fun searchMulticast(seconds: Int, onLog: (String) -> Unit, onFound: (IpcDevice) -> Unit) {
        if (running) return
        running = true
        stop = false
        Thread {
            try {
                val local = bestInterface()
                onLog("本机网卡 ${local?.hostAddress ?: "未识别"}，临时端口收发")
                val s = open(local)
                sock = s
                onLog("组播 $MCAST:$PORT + 广播，持续 ${seconds}s")
                val end = System.currentTimeMillis() + seconds * 1000L
                val mcast = InetAddress.getByName(MCAST)
                val bcast = InetAddress.getByName(BROADCAST)
                while (!stop && System.currentTimeMillis() < end) {
                    for (pkt in probes()) {
                        runCatching { s.send(DatagramPacket(pkt, pkt.size, mcast, PORT)) }
                        runCatching { s.send(DatagramPacket(pkt, pkt.size, bcast, PORT)) }
                        val quiet = System.currentTimeMillis() + 350
                        while (!stop && System.currentTimeMillis() < quiet) drainOnce(s, onFound)
                    }
                }
            } catch (e: Exception) {
                onLog("组播异常: ${e.message}")
            } finally {
                close()
                running = false
                onLog("组播搜索结束")
            }
        }.start()
    }

    /** 跨网段：逐 IP 单播探测（两种报文都发） */
    fun scanRange(
        startIp: String,
        endIp: String,
        onLog: (String) -> Unit,
        onFound: (IpcDevice) -> Unit
    ) {
        if (running) return
        val ips = expand(startIp, endIp, MAX_RANGE)
        if (ips.isEmpty()) {
            onLog("IP 段无效，或超过 $MAX_RANGE 个地址")
            return
        }
        running = true
        stop = false
        Thread {
            try {
                val local = bestInterface()
                val s = open(local)
                sock = s
                onLog("单播扫描 $startIp ~ $endIp，共 ${ips.size} 个地址（本机 ${local?.hostAddress ?: "?"}）")
                var n = 0
                for (ip in ips) {
                    if (stop) break
                    val addr = runCatching { InetAddress.getByName(ip) }.getOrNull()
                    if (addr != null) {
                        for (pkt in probes()) {
                            runCatching { s.send(DatagramPacket(pkt, pkt.size, addr, PORT)) }
                        }
                    }
                    n++
                    if (n % 8 == 0) drainOnce(s, onFound)
                }
                val waitUntil = System.currentTimeMillis() + 2500
                while (!stop && System.currentTimeMillis() < waitUntil) drainOnce(s, onFound)
                onLog("扫描结束，已发 $n 个地址")
            } catch (e: Exception) {
                onLog("扫描异常: ${e.message}")
            } finally {
                close()
                running = false
            }
        }.start()
    }

    // ---------------- 解析 ----------------
    private fun tag(txt: String, name: String): String {
        val m = Regex("<$name>(.*?)</$name>", RegexOption.DOT_MATCHES_ALL).find(txt)
        return m?.groupValues?.get(1)?.trim() ?: ""
    }

    fun parse(txt: String): IpcDevice? {
        if (!txt.contains("<ProbeMatch", ignoreCase = true)) return null
        val mac = tag(txt, "MAC").uppercase().replace(":", "-")
        val ip = tag(txt, "IPv4Address")
        if (mac.isEmpty() && ip.isEmpty()) return null
        return IpcDevice(
            mac = if (mac.isNotEmpty()) mac else ip,
            model = tag(txt, "DeviceDescription").ifEmpty { tag(txt, "DeviceType") },
            sn = tag(txt, "DeviceSN"),
            ip = ip,
            mask = tag(txt, "IPv4SubnetMask").ifEmpty { "255.255.255.0" },
            gw = tag(txt, "IPv4Gateway"),
            httpPort = tag(txt, "HttpPort").toIntOrNull() ?: 80,
            fw = tag(txt, "SoftwareVersion").ifEmpty { tag(txt, "FirmwareVersion") }
                .ifEmpty { tag(txt, "DSPVersion") },
            dhcp = tag(txt, "DHCP").equals("true", true),
            activated = !tag(txt, "Activated").equals("false", true)
        )
    }

    fun expand(a: String, b: String, limit: Int): List<String> {
        val pa = a.trim().split(".").mapNotNull { it.toIntOrNull() }
        val pb = b.trim().split(".").mapNotNull { it.toIntOrNull() }
        if (pa.size != 4 || pb.size != 4) return emptyList()
        if (pa.any { it !in 0..255 } || pb.any { it !in 0..255 }) return emptyList()
        fun v(x: List<Int>) = (x[0] shl 24) or (x[1] shl 16) or (x[2] shl 8) or x[3]
        var va = v(pa)
        var vb = v(pb)
        if (vb < va) {
            val t = va; va = vb; vb = t
        }
        if (vb - va + 1 > limit) return emptyList()
        val out = ArrayList<String>(vb - va + 1)
        for (i in va..vb) {
            out.add("${(i ushr 24) and 255}.${(i ushr 16) and 255}.${(i ushr 8) and 255}.${i and 255}")
        }
        return out
    }
}
