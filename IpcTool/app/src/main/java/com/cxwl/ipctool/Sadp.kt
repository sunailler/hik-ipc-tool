package com.cxwl.ipctool

import android.content.Context
import android.net.wifi.WifiManager
import java.net.DatagramPacket
import java.net.InetAddress
import java.net.MulticastSocket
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
 * 海康 SADP 发现
 *   组播：探测包发到 239.255.255.250:37020
 *   跨网段：对每个 IP 单播发 <IP>:37020
 */
class Sadp(private val ctx: Context) {

    companion object {
        const val MCAST = "239.255.255.250"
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

    private fun probe(): ByteArray {
        val u = UUID.randomUUID().toString().uppercase()
        return ("<?xml version=\"1.0\" encoding=\"utf-8\"?>\r\n" +
                "<Probe><Uuid>$u</Uuid><Types>inquiry</Types></Probe>").toByteArray()
    }

    private fun open(): MulticastSocket {
        val s = MulticastSocket(PORT)
        s.reuseAddress = true
        try {
            s.joinGroup(InetAddress.getByName(MCAST))
        } catch (_: Exception) {
        }
        s.soTimeout = 250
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

    /** 组播搜索，seconds 秒 */
    fun searchMulticast(seconds: Int, onLog: (String) -> Unit, onFound: (IpcDevice) -> Unit) {
        if (running) return
        running = true
        stop = false
        Thread {
            try {
                val s = open()
                sock = s
                onLog("组播探测 $MCAST:$PORT，持续 ${seconds}s")
                val end = System.currentTimeMillis() + seconds * 1000L
                while (!stop && System.currentTimeMillis() < end) {
                    val pkt = probe()
                    s.send(DatagramPacket(pkt, pkt.size, InetAddress.getByName(MCAST), PORT))
                    val quiet = System.currentTimeMillis() + 500
                    while (!stop && System.currentTimeMillis() < quiet) drainOnce(s, onFound)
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

    /** 跨网段：逐 IP 单播探测 */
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
                val s = open()
                sock = s
                onLog("单播扫描 $startIp ~ $endIp，共 ${ips.size} 个地址")
                var n = 0
                for (ip in ips) {
                    if (stop) break
                    val pkt = probe()
                    try {
                        s.send(DatagramPacket(pkt, pkt.size, InetAddress.getByName(ip), PORT))
                    } catch (_: Exception) {
                    }
                    n++
                    if (n % 8 == 0) drainOnce(s, onFound)
                }
                val waitUntil = System.currentTimeMillis() + 2500
                while (!stop && System.currentTimeMillis() < waitUntil) drainOnce(s, onFound)
                onLog("扫描结束，已发 $n 个探测包")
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
        if (!txt.contains("<ProbeMatch")) return null
        val mac = tag(txt, "MAC").uppercase().replace(":", "-")
        val ip = tag(txt, "IPv4Address")
        if (mac.isEmpty() && ip.isEmpty()) return null
        return IpcDevice(
            mac = if (mac.isNotEmpty()) mac else ip,
            model = tag(txt, "DeviceDescription"),
            sn = tag(txt, "DeviceSN"),
            ip = ip,
            mask = tag(txt, "IPv4SubnetMask"),
            gw = tag(txt, "IPv4Gateway"),
            httpPort = tag(txt, "HttpPort").toIntOrNull() ?: 80,
            fw = tag(txt, "SoftwareVersion").ifEmpty { tag(txt, "DSPVersion") },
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
