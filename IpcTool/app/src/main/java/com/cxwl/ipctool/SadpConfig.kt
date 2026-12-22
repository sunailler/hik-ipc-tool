package com.cxwl.ipctool

import android.content.Context
import java.net.DatagramPacket
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.MulticastSocket
import java.net.NetworkInterface
import java.util.UUID

/** SADP 下发结果 */
data class SadpResult(val success: Boolean, val code: String, val message: String)

/**
 * SADP 配置通道（v0.2 新增）
 *
 * 海康的 SADP 不只用来搜索，改 IP / 激活 / 重启也能直接走 UDP：
 *   <Probe><Uuid/><Types>update</Types><MAC/><Password/>
 *          <IPv4Address/><CommandPort/><IPv4SubnetMask/><IPv4Gateway/><DHCP/></Probe>
 *   <Probe><Uuid/><MAC/><Types>activate</Types><Password/></Probe>
 *   <Probe><Uuid/><MAC/><Types>reboot</Types><Password/></Probe>
 * 设备回 <Result>success|denied|riskpassword|notsupport</Result>
 *
 * 相比 ISAPI 的好处：不依赖 HTTP 端口（80 被改/被关/没开 Web 也能改），
 * 未激活设备也能激活。所以批量改 IP 时先走这条路，失败再退回 ISAPI。
 */
class SadpConfig(ctx: Context) {

    private val sadp = Sadp(ctx)

    companion object {
        const val PORT = 37020
        const val MCAST = "239.255.255.250"
        const val BROADCAST = "255.255.255.255"
    }

    // ------------------------------------------------------------ 报文
    private fun uuid() = UUID.randomUUID().toString().uppercase()

    private fun esc(v: String) = v
        .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\"", "&quot;")

    fun updateXml(
        mac: String, password: String, ip: String, mask: String, gw: String,
        dhcp: Boolean = false, cmdPort: Int = 8000
    ): String = "<?xml version=\"1.0\" encoding=\"utf-8\"?>" +
            "<Probe><Uuid>${uuid()}</Uuid><Types>update</Types><PWErrorParse>true</PWErrorParse>" +
            "<MAC>${esc(mac)}</MAC><Password>${esc(password)}</Password>" +
            "<IPv4Address>${esc(ip)}</IPv4Address><CommandPort>$cmdPort</CommandPort>" +
            "<IPv4SubnetMask>${esc(mask)}</IPv4SubnetMask>" +
            "<IPv4Gateway>${esc(gw)}</IPv4Gateway><DHCP>$dhcp</DHCP></Probe>"

    fun activateXml(mac: String, password: String): String =
        "<?xml version=\"1.0\" encoding=\"utf-8\"?>" +
                "<Probe><Uuid>${uuid()}</Uuid><MAC>${esc(mac)}</MAC>" +
                "<Types>activate</Types><Password>${esc(password)}</Password></Probe>"

    fun rebootXml(mac: String, password: String): String =
        "<?xml version=\"1.0\" encoding=\"utf-8\"?>" +
                "<Probe><Uuid>${uuid()}</Uuid><MAC>${esc(mac)}</MAC>" +
                "<Types>reboot</Types><Password>${esc(password)}</Password></Probe>"

    // ------------------------------------------------------------ 业务
    fun updateNetwork(
        mac: String, password: String, ip: String, mask: String, gw: String,
        dhcp: Boolean = false, targetIp: String = ""
    ): SadpResult = send(updateXml(mac, password, ip, mask, gw, dhcp), targetIp)

    fun activate(mac: String, password: String, targetIp: String = ""): SadpResult =
        send(activateXml(mac, password), targetIp)

    fun reboot(mac: String, password: String, targetIp: String = ""): SadpResult =
        send(rebootXml(mac, password), targetIp)

    /** 发出去，等 Result / Status；重试 3 次，单次等 2.5 秒 */
    fun send(xml: String, targetIp: String = "", tries: Int = 3, timeoutMs: Int = 2500): SadpResult {
        val local = sadp.bestInterface()
        val payload = xml.toByteArray(Charsets.UTF_8)
        var last = SadpResult(false, "", "无响应（设备未收到或固件不支持 SADP 下发）")
        for (attempt in 1..tries) {
            var socket: MulticastSocket? = null
            try {
                socket = MulticastSocket(null)
                socket.reuseAddress = true
                var bound = false
                if (local != null) bound = runCatching {
                    socket.bind(InetSocketAddress(local, 0))
                }.isSuccess
                if (!bound) runCatching { socket.bind(InetSocketAddress(0)) }
                runCatching {
                    local?.let { socket.networkInterface = NetworkInterface.getByInetAddress(it) }
                }
                runCatching { socket.timeToLive = 4 }
                runCatching { socket.broadcast = true }
                socket.soTimeout = 300

                val mcast = InetAddress.getByName(MCAST)
                val bcast = InetAddress.getByName(BROADCAST)
                runCatching { socket.send(DatagramPacket(payload, payload.size, mcast, PORT)) }
                runCatching { socket.send(DatagramPacket(payload, payload.size, bcast, PORT)) }
                if (targetIp.isNotBlank()) {
                    runCatching {
                        socket.send(DatagramPacket(payload, payload.size,
                            InetAddress.getByName(targetIp), PORT))
                    }
                }

                val deadline = System.currentTimeMillis() + timeoutMs
                val buf = ByteArray(4096)
                while (System.currentTimeMillis() < deadline) {
                    try {
                        val p = DatagramPacket(buf, buf.size)
                        socket.receive(p)
                        val txt = String(p.data, 0, p.length, Charsets.UTF_8)
                        if (!txt.contains("<Result", true) && !txt.contains("<Status", true)) continue
                        return parseResult(txt)
                    } catch (_: java.net.SocketTimeoutException) {
                        // 继续等到 deadline
                    }
                }
            } catch (e: Exception) {
                last = SadpResult(false, "", "SADP 发送异常：${e.message}")
            } finally {
                runCatching { socket?.close() }
            }
        }
        return last
    }

    private fun parseResult(txt: String): SadpResult {
        val code = Regex("<Result>(.*?)</Result>", RegexOption.DOT_MATCHES_ALL)
            .find(txt)?.groupValues?.get(1)?.trim()
            ?: Regex("<Status>(.*?)</Status>", RegexOption.DOT_MATCHES_ALL)
                .find(txt)?.groupValues?.get(1)?.trim()
            ?: ""
        val ok = code.equals("success", true) || code.equals("ok", true)
        val msg = when (code.lowercase()) {
            "success", "ok" -> "SADP 下发成功"
            "denied" -> "设备拒绝：密码错误或权限不足"
            "failure" -> "设备未接受参数（网段/掩码/网关不合法？）"
            "riskpassword" -> "密码强度不足"
            "notsupport" -> "该固件不支持 SADP 下发，请走 ISAPI"
            else -> if (code.isEmpty()) "设备返回空结果" else "未知结果：$code"
        }
        return SadpResult(ok, code, msg)
    }
}
