package com.cxwl.ipctool

import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.util.UUID

/**
 * 海康 ISAPI（HTTP Digest）
 * 只做 demo 需要的四件事：改 IP、改名称、校时、改密码
 */
class Isapi(
    private val ip: String,
    private val port: Int = 80,
    private val user: String = "admin",
    private val pwd: String = ""
) {

    private fun md5(s: String): String {
        val d = MessageDigest.getInstance("MD5").digest(s.toByteArray(Charsets.UTF_8))
        val sb = StringBuilder()
        for (b in d) sb.append(String.format("%02x", b))
        return sb.toString()
    }

    private fun digestHeader(challenge: String, method: String, path: String): String {
        val map = HashMap<String, String>()
        challenge.removePrefix("Digest ").split(",").forEach {
            val i = it.indexOf('=')
            if (i > 0) map[it.substring(0, i).trim().lowercase()] =
                it.substring(i + 1).trim().trim('"')
        }
        val realm = map["realm"] ?: ""
        val nonce = map["nonce"] ?: ""
        val qop = map["qop"] ?: ""
        val algo = (map["algorithm"] ?: "MD5").uppercase()
        val opaque = map["opaque"]
        val ha1 = md5("$user:$realm:$pwd")
        val ha2 = md5("$method:$path")
        val nc = "00000001"
        val cnonce = UUID.randomUUID().toString().replace("-", "").take(16)
        val sb = StringBuilder()
        if (qop.contains("auth")) {
            val resp = md5("$ha1:$nonce:$nc:$cnonce:auth:$ha2")
            sb.append("Digest username=\"$user\", realm=\"$realm\", nonce=\"$nonce\", ")
            sb.append("uri=\"$path\", algorithm=$algo, response=\"$resp\", ")
            sb.append("qop=auth, nc=$nc, cnonce=\"$cnonce\"")
        } else {
            val resp = md5("$ha1:$nonce:$ha2")
            sb.append("Digest username=\"$user\", realm=\"$realm\", nonce=\"$nonce\", ")
            sb.append("uri=\"$path\", algorithm=$algo, response=\"$resp\"")
        }
        if (!opaque.isNullOrEmpty()) sb.append(", opaque=\"$opaque\"")
        return sb.toString()
    }

    private class Resp(val code: Int, val body: String, val challenge: String)

    private fun once(method: String, path: String, body: ByteArray?, auth: String?): Resp {
        val url = URL("http://$ip:$port$path")
        val c = url.openConnection() as HttpURLConnection
        c.requestMethod = method
        c.connectTimeout = 6000
        c.readTimeout = 8000
        c.instanceFollowRedirects = false
        c.setRequestProperty("Accept", "application/xml, */*")
        if (auth != null) c.setRequestProperty("Authorization", auth)
        if (body != null) {
            c.doOutput = true
            c.setRequestProperty("Content-Type", "application/xml")
            c.setRequestProperty("Content-Length", body.size.toString())
            c.outputStream.use { it.write(body) }
        }
        val code = try {
            c.responseCode
        } catch (e: Exception) {
            c.disconnect()
            throw e
        }
        val text = try {
            (if (code in 200..299) c.inputStream else c.errorStream)?.use {
                it.readBytes().toString(Charsets.UTF_8)
            } ?: ""
        } catch (e: Exception) {
            ""
        }
        val ch = c.getHeaderField("WWW-Authenticate") ?: ""
        c.disconnect()
        return Resp(code, text, ch)
    }

    private fun request(method: String, path: String, body: String? = null): Resp {
        var r = once(method, path, body?.toByteArray(Charsets.UTF_8), null)
        if (r.code == 401 && r.challenge.isNotEmpty()) {
            r = once(method, path, body?.toByteArray(Charsets.UTF_8), digestHeader(r.challenge, method, path))
        }
        return r
    }

    private fun errText(r: Resp): String {
        val t = r.body
        val code = Regex("<statusCode>(.*?)</statusCode>").find(t)?.groupValues?.get(1) ?: ""
        val sub = Regex("<subStatusCode>(.*?)</subStatusCode>").find(t)?.groupValues?.get(1) ?: ""
        val str = Regex("<statusString>(.*?)</statusString>").find(t)?.groupValues?.get(1) ?: ""
        val s = listOf(code, str, sub).filter { it.isNotEmpty() }.joinToString(" ")
        return if (s.isNotEmpty()) s else "HTTP ${r.code}"
    }

    /** 读回整份配置，改 v4 段，再 PUT 回去；失败退回最小报文 */
    fun setIp(newIp: String, mask: String, gw: String): Pair<Boolean, String> {
        val path = "/ISAPI/System/Network/interfaces/1"
        val cur = request("GET", path)
        if (cur.code == 200 && cur.body.contains("<IPAddress>")) {
            val patched = patchV4(cur.body, newIp, mask, gw)
            val put = request("PUT", path, patched)
            if (put.code in 200..201) return true to "IP 已改为 $newIp"
        }
        val minimal = "<?xml version=\"1.0\" encoding=\"utf-8\"?>" +
                "<NetworkInterface version=\"2.0\" xmlns=\"http://www.hikvision.com/ver20/XMLSchema\">" +
                "<id>1</id><IPAddress><ipVersion>v4</ipVersion>" +
                "<addressingType>static</addressingType>" +
                "<ipAddress>$newIp</ipAddress><subnetMask>$mask</subnetMask>" +
                "<DefaultGateway><ipAddress>$gw</ipAddress></DefaultGateway>" +
                "</IPAddress></NetworkInterface>"
        val put2 = request("PUT", path, minimal)
        if (put2.code in 200..201) return true to "IP 已改为 $newIp"
        return false to "改 IP 失败：${errText(put2)}"
    }

    fun patchV4(xml: String, newIp: String, mask: String, gw: String): String {
        val re = Regex("<IPAddress>.*?v4.*?</IPAddress>", RegexOption.DOT_MATCHES_ALL)
        val seg = re.find(xml)?.value ?: return xml
        var s = seg
        s = s.replaceFirst(Regex("<addressingType>.*?</addressingType>"),
            "<addressingType>static</addressingType>")
        s = s.replaceFirst(Regex("<ipAddress>.*?</ipAddress>"), "<ipAddress>$newIp</ipAddress>")
        s = s.replaceFirst(Regex("<subnetMask>.*?</subnetMask>"), "<subnetMask>$mask</subnetMask>")
        if (gw.isNotEmpty()) {
            s = s.replaceFirst(Regex("(<DefaultGateway>\\s*<ipAddress>).*?(</ipAddress>)"),
                "$1$gw$2")
        }
        return xml.replaceFirst(seg, s)
    }

    fun setTime(): Pair<Boolean, String> {
        val t = java.text.SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'+08:00'", java.util.Locale.US)
            .format(java.util.Date())
        val body = "<?xml version=\"1.0\" encoding=\"utf-8\"?>" +
                "<Time version=\"2.0\" xmlns=\"http://www.hikvision.com/ver20/XMLSchema\">" +
                "<timeMode>manual</timeMode><localTime>$t</localTime></Time>"
        val r = request("PUT", "/ISAPI/System/time", body)
        return if (r.code in 200..201) true to "校时成功" else false to "校时失败：${errText(r)}"
    }

    fun setName(name: String): Pair<Boolean, String> {
        val body = "<?xml version=\"1.0\" encoding=\"utf-8\"?>" +
                "<DeviceInfo version=\"2.0\" xmlns=\"http://www.hikvision.com/ver20/XMLSchema\">" +
                "<deviceName>$name</deviceName></DeviceInfo>"
        val r = request("PUT", "/ISAPI/System/deviceInfo", body)
        return if (r.code in 200..201) true to "名称改为 $name" else false to "改名失败：${errText(r)}"
    }

    fun changePassword(newPwd: String): Pair<Boolean, String> {
        val body = "<?xml version=\"1.0\" encoding=\"utf-8\"?>" +
                "<User version=\"2.0\" xmlns=\"http://www.hikvision.com/ver20/XMLSchema\">" +
                "<id>1</id><userName>admin</userName><password>$newPwd</password></User>"
        val r = request("PUT", "/ISAPI/Security/users/1", body)
        return if (r.code in 200..201) true to "密码已修改" else false to "改密码失败：${errText(r)}"
    }
}
