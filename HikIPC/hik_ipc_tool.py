#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
海康 IPC 批量运维工具（单文件，仅用 Python 标准库，免 pip 安装）

功能
  1. SADP 搜索：局域网组播 239.255.255.250:37020（同时发 inquiry + inquiry_v32）
  2. 跨网段搜索：按 IP 段逐个单播探测（需三层路由可达）
  3. 批量改 IP / 掩码 / 网关 / HTTP 端口 / DHCP：先走 SADP 下发，失败退 ISAPI
  4. 批量改密码、批量改设备名（前缀+序号）、批量校时、批量重启、批量激活
     （重启/激活优先 SADP，未激活设备也能处理）
  5. 台账导出 CSV（Excel 直接打开不乱码）

运行
  Windows:  双击 启动.bat    或   python hik_ipc_tool.py
  然后浏览器自动打开 http://127.0.0.1:8765

协议说明
  SADP 探测包（官方 SADPTool 一致）：
    <?xml version="1.0" encoding="utf-8"?>
    <Probe><Uuid>UUID</Uuid><Types>inquiry</Types></Probe>
  发到 239.255.255.250:37020（组播）或 <设备IP>:37020（单播，跨网段用）
  设备回 ProbeMatch XML：DeviceType/DeviceSN/MAC/IPv4Address/.../Activated

  SADP 下发包（改 IP / 激活 / 重启，UDP 37020，回 <Result>success|denied|...）：
    <Probe><Uuid/><Types>update</Types><MAC/><Password/>
           <IPv4Address/><CommandPort/><IPv4SubnetMask/><IPv4Gateway/><DHCP/></Probe>
    <Probe><Uuid/><MAC/><Types>activate</Types><Password/></Probe>
    <Probe><Uuid/><MAC/><Types>reboot</Types><Password/></Probe>
  下发用临时端口收发，不抢 37020，SADPTool 同时开着也不打架。

  其余配置走 ISAPI（HTTP Digest），端口默认 80
"""

import concurrent.futures
import hashlib
import http.client
import json
import os
import socket
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SADP_PORT = 37020
SADP_MCAST = "239.255.255.250"
APP_PORT = 8765
VERSION = "0.2.0"


# ----------------------------------------------------------------------------
# SADP 探测
# ----------------------------------------------------------------------------
def probe_packet(kind="inquiry") -> bytes:
    u = str(uuid.uuid4()).upper()
    return ('<?xml version="1.0" encoding="utf-8"?>\r\n'
            '<Probe><Uuid>%s</Uuid><Types>%s</Types></Probe>' % (u, kind)).encode("utf-8")


def probe_packets():
    """inquiry + inquiry_v32 一起发：部分老固件只认 v32，只发一种会“ping 得通却搜不到”"""
    return [probe_packet("inquiry"), probe_packet("inquiry_v32")]


def _is_mac(mac):
    m = _norm_mac(mac)
    if len(m) != 17:
        return False
    return all(c in "0123456789ABCDEF-" for c in m)


def _norm_mac(mac: str) -> str:
    return (mac or "").strip().upper().replace(":", "-")


def parse_probe_match(raw: bytes):
    """把 SADP 回包解析成 dict，解析失败返回 None"""
    txt = raw.decode("utf-8", "ignore")
    i = txt.find("<ProbeMatch")
    if i < 0:
        return None
    txt = txt[i:]
    j = txt.find("</ProbeMatch>")
    if j > 0:
        txt = txt[:j + len("</ProbeMatch>")]
    else:
        return None
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(txt)
    except Exception:
        return None
    d = {}
    for child in root:
        if isinstance(child.tag, str):
            d[child.tag] = (child.text or "").strip()
    if not d.get("MAC") and not d.get("IPv4Address"):
        return None
    return {
        "model": d.get("DeviceDescription", ""),
        "sn": d.get("DeviceSN", ""),
        "mac": _norm_mac(d.get("MAC", "")),
        "ip": d.get("IPv4Address", ""),
        "mask": d.get("IPv4SubnetMask", ""),
        "gw": d.get("IPv4Gateway", ""),
        "dhcp": d.get("DHCP", "false").lower() == "true",
        "httpPort": d.get("HttpPort", ""),
        "cmdPort": d.get("CommandPort", ""),
        "fw": d.get("SoftwareVersion", "") or d.get("DSPVersion", ""),
        "activated": d.get("Activated", "true").lower() == "true",
        "devType": d.get("DeviceType", ""),
        "devLock": d.get("DeviceLock", ""),
        "bootTime": d.get("BootTime", ""),
        "srcIp": "",
        "lastSeen": time.time(),
        "result": "",
        "busy": False,
    }


def local_ips():
    """本机 IPv4 列表，用于选择探测网卡"""
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("223.5.5.5", 53))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    return sorted(x for x in ips if not x.startswith("127."))


class Discovery:
    """一个 socket 同时负责发探测包、收回包"""

    def __init__(self):
        self.lock = threading.Lock()
        self.devices = {}          # mac -> dict
        self.logs = []
        self.running = False
        self.seq = 0
        self.progress = {"mode": "", "sent": 0, "total": 0}
        self._stop = threading.Event()
        self._sock = None

    # -- 日志 --
    def log(self, msg):
        with self.lock:
            self.seq += 1
            self.logs.append({"id": self.seq, "t": time.strftime("%H:%M:%S"), "m": msg})
            if len(self.logs) > 800:
                del self.logs[:200]
        print("[%s] %s" % (time.strftime("%H:%M:%S"), msg))

    # -- socket --
    def _open(self, iface="0.0.0.0"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SIO_UDP_CONNRESET"):
            # Windows: 目标端口没开时会收到 ICMP 端口不可达，默认会让 recv 抛
            # WSAECONNRESET(10054)，这里关掉
            try:
                s.ioctl(socket.SIO_UDP_CONNRESET, False)
            except Exception:
                pass
        try:
            s.bind((iface, SADP_PORT))
        except OSError:
            # 端口被 SADPTool 占用时退回随机端口，组播回包可能收不到，
            # 但单播（跨网段）回包照常
            s.bind((iface, 0))
            self.log("端口 %d 被占用，改用随机端口（组播回包可能收不全，单播不受影响）" % SADP_PORT)
        try:
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 0)
        except Exception:
            pass
        try:
            mreq = socket.inet_aton(SADP_MCAST) + socket.inet_aton(iface)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except Exception:
            pass
        s.settimeout(0.5)
        return s

    def _receiver(self, sock):
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                if self._stop.is_set():
                    return
                time.sleep(0.05)
                continue
            dev = parse_probe_match(data)
            if not dev:
                continue
            dev["srcIp"] = addr[0]
            key = dev["mac"] or dev["ip"] or addr[0]
            with self.lock:
                old = self.devices.get(key)
                if old:
                    dev["result"] = old.get("result", "")
                    dev["busy"] = old.get("busy", False)
                    dev["firstSeen"] = old.get("firstSeen", time.time())
                else:
                    dev["firstSeen"] = time.time()
                self.devices[key] = dev

    # -- 开始 --
    def start(self, mode="mcast", iface="0.0.0.0", start_ip="", end_ip="",
              port=SADP_PORT, duration=5):
        with self.lock:
            if self.running:
                return False, "正在运行中"
            self.running = True
        self._stop.clear()

        def run():
            try:
                sock = self._open(iface)
                self._sock = sock
                th = threading.Thread(target=self._receiver, args=(sock,), daemon=True)
                th.start()
                if mode == "mcast":
                    self.progress = {"mode": "组播", "sent": 0, "total": 0}
                    self.log("组播探测 %s:%d（本机网卡 %s），持续 %d 秒" %
                             (SADP_MCAST, SADP_PORT, iface, duration))
                    end = time.time() + max(1, duration)
                    while time.time() < end and not self._stop.is_set():
                        for pkt in probe_packets():
                            try:
                                sock.sendto(pkt, (SADP_MCAST, SADP_PORT))
                            except OSError as e:
                                self.log("发送失败: %s" % e)
                        time.sleep(0.6)
                else:
                    ips = expand_range(start_ip, end_ip)
                    if not ips:
                        self.log("IP 段无效：%s - %s" % (start_ip, end_ip))
                        return
                    self.progress = {"mode": "跨网段", "sent": 0, "total": len(ips)}
                    self.log("跨网段单播探测 %s ~ %s，共 %d 个地址，端口 %d" %
                             (start_ip, end_ip, len(ips), port))
                    pkt = probe_packets()
                    n = 0
                    for ip in ips:
                        if self._stop.is_set():
                            break
                        try:
                            for one in pkt:
                                sock.sendto(one, (ip, port))
                        except OSError:
                            pass
                        n += 1
                        if n % 32 == 0:
                            self.progress["sent"] = n
                            time.sleep(0.01)
                        if n % 512 == 0:
                            pkt = probe_packets()
                    self.progress["sent"] = n
                    # 收尾等待回包
                    self.log("发送完毕，等待回包…")
                    time.sleep(2.5)
                with self.lock:
                    cnt = len(self.devices)
                self.log("搜索结束，当前共 %d 台设备" % cnt)
            except Exception as e:
                self.log("搜索异常: %s" % e)
            finally:
                self.running = False
                try:
                    if self._sock:
                        self._sock.close()
                except Exception:
                    pass
                self._sock = None

        threading.Thread(target=run, daemon=True).start()
        return True, "已开始"

    def stop(self):
        self._stop.set()
        self.running = False
        self.log("已请求停止")

    def snapshot(self):
        with self.lock:
            devs = sorted(self.devices.values(), key=lambda d: ip_key(d.get("ip", "")))
            return [dict(d) for d in devs]

    def logs_since(self, since=0):
        with self.lock:
            return [x for x in self.logs if x["id"] > since]

    def clear(self):
        with self.lock:
            self.devices.clear()
        self.log("已清空设备列表")


def ip_key(ip):
    try:
        return tuple(int(x) for x in ip.split("."))
    except Exception:
        return (999, 999, 999, 999)


def expand_range(a, b, limit=65536):
    try:
        pa = [int(x) for x in a.strip().split(".")]
        pb = [int(x) for x in b.strip().split(".")]
        if len(pa) != 4 or len(pb) != 4:
            return []
        va = (pa[0] << 24) | (pa[1] << 16) | (pa[2] << 8) | pa[3]
        vb = (pb[0] << 24) | (pb[1] << 16) | (pb[2] << 8) | pb[3]
        if vb < va:
            va, vb = vb, va
        if vb - va > limit:
            return []
        out = []
        for v in range(va, vb + 1):
            out.append("%d.%d.%d.%d" % ((v >> 24) & 255, (v >> 16) & 255, (v >> 8) & 255, v & 255))
        return out
    except Exception:
        return []


# ----------------------------------------------------------------------------
# ISAPI（HTTP Digest）
# ----------------------------------------------------------------------------
def _md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _parse_digest(hdr):
    d = {}
    if hdr.lower().startswith("digest "):
        hdr = hdr[7:]
    for part in hdr.split(","):
        k, _, v = part.strip().partition("=")
        if k:
            d[k.strip().lower()] = v.strip().strip('"')
    return d


def _digest_header(challenge, method, path, user, pwd):
    c = _parse_digest(challenge)
    realm = c.get("realm", "")
    nonce = c.get("nonce", "")
    qop = c.get("qop", "")
    algo = (c.get("algorithm") or "MD5").upper()
    opaque = c.get("opaque", "")
    ha1 = _md5("%s:%s:%s" % (user, realm, pwd))
    if algo == "MD5-SESS":
        cnonce0 = uuid.uuid4().hex[:16]
        ha1 = _md5("%s:%s:%s" % (ha1, nonce, cnonce0))
    ha2 = _md5("%s:%s" % (method, path))
    nc = "00000001"
    cnonce = uuid.uuid4().hex[:16]
    if "auth" in qop:
        resp = _md5("%s:%s:%s:%s:auth:%s" % (ha1, nonce, nc, cnonce, ha2))
        out = ('Digest username="%s", realm="%s", nonce="%s", uri="%s", '
               'algorithm=%s, response="%s", qop=auth, nc=%s, cnonce="%s"'
               % (user, realm, nonce, path, algo, resp, nc, cnonce))
    else:
        resp = _md5("%s:%s:%s" % (ha1, nonce, ha2))
        out = ('Digest username="%s", realm="%s", nonce="%s", uri="%s", '
               'algorithm=%s, response="%s"' % (user, realm, nonce, path, algo, resp))
    if opaque:
        out += ', opaque="%s"' % opaque
    return out


class Isapi:
    def __init__(self, ip, port=80, user="admin", pwd="", timeout=8):
        self.ip = ip
        self.port = int(port or 80)
        self.user = user or "admin"
        self.pwd = pwd or ""
        self.timeout = timeout

    def request(self, method, path, body=None, ctype="application/xml"):
        headers = {"Accept": "application/xml, */*"}
        if body is not None:
            headers["Content-Type"] = ctype
            headers["Content-Length"] = str(len(body))
        auth = None
        for attempt in (0, 1):
            conn = http.client.HTTPConnection(self.ip, self.port, timeout=self.timeout)
            h = dict(headers)
            if auth:
                h["Authorization"] = auth
            try:
                conn.request(method, path, body=body, headers=h)
                r = conn.getresponse()
                data = r.read()
                status = r.status
                hdr = r.getheader("WWW-Authenticate", "")
            except Exception as e:
                return 0, "", "连接失败: %s" % e
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            text = data.decode("utf-8", "ignore")
            if status == 401 and attempt == 0 and hdr:
                auth = _digest_header(hdr, method, path, self.user, self.pwd)
                continue
            return status, text, ""
        return 0, "", "认证失败"

    # -- 基础信息 --
    def device_info(self):
        st, txt, err = self.request("GET", "/ISAPI/System/deviceInfo")
        return st, txt, err

    def network(self):
        return self.request("GET", "/ISAPI/System/Network/interfaces/1")

    def set_ip(self, ip, mask, gw, dhcp=False, http_port=None):
        """改网络参数。先读回整份配置再改（兼容性最好），失败再退回最小报文"""
        msgs = []
        st, cur, err = self.network()
        if st == 200 and "<IPAddress>" in cur:
            body = patch_v4(cur, ip, mask, gw, dhcp)
            st2, txt2, err2 = self.request("PUT", "/ISAPI/System/Network/interfaces/1",
                                           body.encode("utf-8"))
            if st2 in (200, 201):
                return self._ip_ok(ip, http_port)
            msgs.append("读回改写失败(%s %s)" % (st2, isapi_error(txt2) or err2))
        # 兜底：最简报文
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<NetworkInterface version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            '<id>1</id><IPAddress>'
            '<ipVersion>v4</ipVersion>'
            '<addressingType>%s</addressingType>'
            '<ipAddress>%s</ipAddress>'
            '<subnetMask>%s</subnetMask>'
            '<DefaultGateway><ipAddress>%s</ipAddress></DefaultGateway>'
            '</IPAddress></NetworkInterface>'
        ) % ("dhcp" if dhcp else "static", ip, mask, gw)
        st3, txt3, err3 = self.request("PUT", "/ISAPI/System/Network/interfaces/1", body.encode())
        if st3 in (200, 201):
            return self._ip_ok(ip, http_port)
        msgs.append("最简报文失败(%s %s)" % (st3, isapi_error(txt3) or err3))
        return False, "改 IP 失败：" + "；".join(msgs)

    def _ip_ok(self, ip, http_port):
        msg = "IP 已改为 %s" % ip
        if http_port:
            ok2, m2 = self.set_http_port(http_port)
            msg += "；" + m2
        return True, msg

    def set_http_port(self, port):
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<NetworkPort version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                '<HttpPort>%d</HttpPort></NetworkPort>' % int(port))
        st, txt, err = self.request("PUT", "/ISAPI/System/Network/ports", body.encode())
        if st in (200, 201):
            return True, "HTTP 端口改为 %d" % int(port)
        return False, "改 HTTP 端口失败(%s) %s" % (st, isapi_error(txt) or err)

    def set_name(self, name):
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<DeviceInfo version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                '<deviceName>%s</deviceName></DeviceInfo>' % escape_xml(name))
        st, txt, err = self.request("PUT", "/ISAPI/System/deviceInfo", body.encode())
        if st in (200, 201):
            return True, "名称改为 %s" % name
        return False, "改名称失败(%s) %s" % (st, isapi_error(txt) or err)

    def set_time(self):
        t = time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime())
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<Time version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                '<timeMode>manual</timeMode><localTime>%s</localTime></Time>' % t)
        st, txt, err = self.request("PUT", "/ISAPI/System/time", body.encode())
        if st in (200, 201):
            return True, "校时成功 %s" % t[:19]
        return False, "校时失败(%s) %s" % (st, isapi_error(txt) or err)

    def change_password(self, newpwd):
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<User version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                '<id>1</id><userName>admin</userName><password>%s</password></User>'
                % escape_xml(newpwd))
        st, txt, err = self.request("PUT", "/ISAPI/Security/users/1", body.encode())
        if st in (200, 201):
            return True, "密码已修改"
        return False, "改密码失败(%s) %s" % (st, isapi_error(txt) or err)

    def activate(self, pwd):
        body = ('<?xml version="1.0" encoding="utf-8"?>'
                '<ActivateInfo version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                '<password>%s</password></ActivateInfo>' % escape_xml(pwd))
        # 未激活设备 401 之前也能激活，这里先不走认证失败重试
        st, txt, err = self.request("POST", "/ISAPI/System/activate", body.encode())
        if st in (200, 201):
            return True, "激活成功，密码 %s" % pwd
        return False, "激活失败(%s) %s" % (st, isapi_error(txt) or err)

    def reboot(self):
        st, txt, err = self.request("PUT", "/ISAPI/System/reboot",
                                    b'<?xml version="1.0" encoding="utf-8"?><Reboot/>')
        if st in (200, 201, 204):
            return True, "已下发重启"
        return False, "重启失败(%s) %s" % (st, isapi_error(txt) or err)


def escape_xml(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def patch_v4(xml, ip, mask, gw, dhcp=False):
    """在设备读回的接口 XML 里就地改 v4 段，其余原样保留"""
    import re
    m = re.search(r"<IPAddress>(?:(?!</IPAddress>).)*?v4(?:(?!</IPAddress>).)*?</IPAddress>",
                  xml, re.S)
    seg = m.group(0) if m else None
    if not seg:
        return xml
    new = seg
    if re.search(r"<addressingType>.*?</addressingType>", new, re.S):
        new = re.sub(r"<addressingType>.*?</addressingType>",
                     "<addressingType>%s</addressingType>" % ("dhcp" if dhcp else "static"),
                     new, count=1, flags=re.S)
    if re.search(r"<ipAddress>.*?</ipAddress>", new, re.S):
        new = re.sub(r"<ipAddress>.*?</ipAddress>", "<ipAddress>%s</ipAddress>" % ip,
                     new, count=1, flags=re.S)
    if re.search(r"<subnetMask>.*?</subnetMask>", new, re.S):
        new = re.sub(r"<subnetMask>.*?</subnetMask>", "<subnetMask>%s</subnetMask>" % mask,
                     new, count=1, flags=re.S)
    if gw:
        if re.search(r"<DefaultGateway>\s*<ipAddress>.*?</ipAddress>", new, re.S):
            new = re.sub(r"(<DefaultGateway>\s*<ipAddress>).*?(</ipAddress>)",
                         lambda mm: mm.group(1) + gw + mm.group(2), new, count=1, flags=re.S)
    return xml.replace(seg, new, 1)


def isapi_error(txt):
    if not txt:
        return ""
    try:
        import re
        sc = re.search(r"<statusString>(.*?)</statusString>", txt, re.S)
        sub = re.search(r"<subStatusCode>(.*?)</subStatusCode>", txt, re.S)
        code = re.search(r"<statusCode>(.*?)</statusCode>", txt, re.S)
        parts = []
        if code:
            parts.append(code.group(1))
        if sc:
            parts.append(sc.group(1))
        if sub:
            parts.append(sub.group(1))
        return " ".join(parts)
    except Exception:
        return txt[:80]


# ----------------------------------------------------------------------------
# SADP 下发：改 IP / 激活 / 重启（不走 HTTP，未激活或 Web 关闭也能用）
# ----------------------------------------------------------------------------
SADP_BROADCAST = "255.255.255.255"

_SADP_CODE_MSG = {
    "success": "SADP 下发成功",
    "ok": "SADP 下发成功",
    "denied": "设备拒绝：密码错误或权限不足",
    "failure": "设备未接受参数（网段/掩码/网关不合法？）",
    "riskpassword": "密码强度不足",
    "notsupport": "该固件不支持 SADP 下发，请走 ISAPI",
}


def _xml_esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def sadp_update_xml(mac, pwd, ip, mask, gw, dhcp=False, cmd_port=8000):
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<Probe><Uuid>%s</Uuid><Types>update</Types><PWErrorParse>true</PWErrorParse>'
            '<MAC>%s</MAC><Password>%s</Password>'
            '<IPv4Address>%s</IPv4Address><CommandPort>%d</CommandPort>'
            '<IPv4SubnetMask>%s</IPv4SubnetMask><IPv4Gateway>%s</IPv4Gateway>'
            '<DHCP>%s</DHCP></Probe>'
            % (str(uuid.uuid4()).upper(), _xml_esc(mac), _xml_esc(pwd), _xml_esc(ip),
               cmd_port, _xml_esc(mask), _xml_esc(gw), "true" if dhcp else "false"))


def sadp_activate_xml(mac, pwd):
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<Probe><Uuid>%s</Uuid><MAC>%s</MAC><Types>activate</Types>'
            '<Password>%s</Password></Probe>'
            % (str(uuid.uuid4()).upper(), _xml_esc(mac), _xml_esc(pwd)))


def sadp_reboot_xml(mac, pwd):
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<Probe><Uuid>%s</Uuid><MAC>%s</MAC><Types>reboot</Types>'
            '<Password>%s</Password></Probe>'
            % (str(uuid.uuid4()).upper(), _xml_esc(mac), _xml_esc(pwd)))


def sadp_send(xml, target_ip="", iface="0.0.0.0", tries=3, timeout=2.5):
    """发一条 SADP 下发报文，等 <Result>/<Status>。返回 (ok, msg, code)"""
    payload = xml.encode("utf-8")
    last = (False, "无响应（设备没收到，或固件不支持 SADP 下发）", "")
    for _ in range(max(1, tries)):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SIO_UDP_CONNRESET"):
                try:
                    s.ioctl(socket.SIO_UDP_CONNRESET, False)
                except Exception:
                    pass
            # 用临时端口：设备把回包发回源端口，不必和 SADPTool 抢 37020
            s.bind((iface, 0))
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            except Exception:
                pass
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            except Exception:
                pass
            s.settimeout(0.4)
            for dst in ((SADP_MCAST, SADP_PORT), (SADP_BROADCAST, SADP_PORT)):
                try:
                    s.sendto(payload, dst)
                except OSError:
                    pass
            if target_ip:
                try:
                    s.sendto(payload, (target_ip, SADP_PORT))
                except OSError:
                    pass
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    data, _addr = s.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                txt = data.decode("utf-8", "ignore")
                if "<Result" not in txt and "<Status" not in txt:
                    continue
                code = ""
                for tag in ("Result", "Status"):
                    a = txt.find("<%s>" % tag)
                    b = txt.find("</%s>" % tag)
                    if a >= 0 and b > a:
                        code = txt[a + len(tag) + 2:b].strip()
                        break
                low = code.lower()
                ok = low in ("success", "ok")
                msg = _SADP_CODE_MSG.get(low) or ("未知结果：%s" % code if code else "设备返回空结果")
                return ok, msg, code
        except Exception as e:
            last = (False, "SADP 发送异常: %s" % e, "")
        finally:
            try:
                if s:
                    s.close()
            except Exception:
                pass
        time.sleep(0.2)
    return last


def sadp_update(mac, pwd, ip, mask, gw, dhcp=False, target_ip="", iface="0.0.0.0"):
    return sadp_send(sadp_update_xml(mac, pwd, ip, mask, gw, dhcp), target_ip, iface)


def sadp_activate(mac, pwd, target_ip="", iface="0.0.0.0"):
    return sadp_send(sadp_activate_xml(mac, pwd), target_ip, iface)


def sadp_reboot(mac, pwd, target_ip="", iface="0.0.0.0"):
    return sadp_send(sadp_reboot_xml(mac, pwd), target_ip, iface)


# ----------------------------------------------------------------------------
# 批量执行
# ----------------------------------------------------------------------------
class Runner:
    def __init__(self, disco: Discovery):
        self.d = disco

    def run(self, targets, action, p, workers=4):
        """targets: [ip]；action: ip/pwd/name/time/reboot/activate"""
        if not targets:
            return "没有选中设备"

        def one(idx):
            ip = targets[idx]
            dev = find_dev(self.d, ip)
            if not dev:
                self.d.log("[%s] 列表里已找不到这台设备，跳过（IP 可能已变，请重新搜索）" % ip)
                return
            with self.d.lock:
                if dev.get("busy"):
                    return
                dev["busy"] = True
                dev["result"] = "执行中…"
            try:
                port = int(dev.get("httpPort") or 80)
                cli = Isapi(ip, port, p.get("user") or "admin", p.get("oldpwd") or "")
                pwd = p.get("oldpwd") or ""
                mac = _norm_mac(dev.get("mac", ""))
                if action == "ip":
                    newip = p["newIps"].get(ip)
                    ok, msg = False, ""
                    # ① SADP 通道优先：不依赖 HTTP 端口，80 被改/Web 关掉也能改
                    if pwd and _is_mac(mac):
                        ok, msg, code = sadp_update(mac, pwd, newip, p["mask"], p["gw"],
                                                    bool(p.get("dhcp")), ip)
                        if ok:
                            msg = "SADP 改 IP → %s" % newip
                    # ② ISAPI 兜底
                    if not ok:
                        ok2, msg2 = cli.set_ip(newip, p["mask"], p["gw"],
                                               bool(p.get("dhcp")),
                                               p.get("httpPort") and int(p["httpPort"]))
                        if ok2:
                            ok, msg = True, "ISAPI 改 IP → %s" % newip
                        else:
                            msg = ("%s / %s" % (msg, msg2)) if msg else msg2
                elif action == "pwd":
                    ok, msg = cli.change_password(p["newpwd"])
                elif action == "name":
                    ok, msg = cli.set_name(p["nameMap"].get(ip, p.get("name", "")))
                elif action == "time":
                    ok, msg = cli.set_time()
                elif action == "reboot":
                    ok, msg = False, ""
                    if pwd and _is_mac(mac):
                        ok, msg, _c = sadp_reboot(mac, pwd, ip)
                    if not ok:
                        ok2, msg2 = cli.reboot()
                        ok, msg = (True, "已重启（ISAPI）") if ok2 else (False, msg or msg2)
                elif action == "activate":
                    newp = p.get("newpwd") or p.get("pwd") or ""
                    ok, msg = False, ""
                    if _is_mac(mac):
                        ok, msg, _c = sadp_activate(mac, newp, ip)
                    if not ok:
                        ok2, msg2 = cli.activate(newp)
                        ok, msg = (ok2, msg2) if ok2 else (False, msg or msg2)
                else:
                    ok, msg = False, "未知操作"
            except Exception as e:
                ok, msg = False, "异常: %s" % e
            with self.d.lock:
                dev["busy"] = False
                dev["result"] = ("✔ " if ok else "✘ ") + msg
            self.d.log("[%s] %s" % (ip, msg))

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(16, workers))) as ex:
            list(ex.map(one, range(len(targets))))
        return "执行完成，共 %d 台" % len(targets)


def find_dev(disco, ip):
    with disco.lock:
        for d in disco.devices.values():
            if d.get("ip") == ip:
                return d
    return None


DISCO = Discovery()
RUNNER = Runner(DISCO)


# ----------------------------------------------------------------------------
# Web 服务
# ----------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "HikIPCTool/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/state":
            q = self.path.split("?")
            since = 0
            if len(q) > 1 and "since=" in q[1]:
                try:
                    since = int(q[1].split("since=")[1].split("&")[0])
                except Exception:
                    since = 0
            data = {
                "devices": DISCO.snapshot(),
                "logs": DISCO.logs_since(since),
                "running": DISCO.running,
                "progress": DISCO.progress,
                "ips": local_ips(),
                "version": VERSION,
            }
            return self._send(200, json.dumps(data, ensure_ascii=False))
        if path == "/api/export.csv":
            return self.export_csv()
        return self._send(404, "not found", "text/plain; charset=utf-8")

    def export_csv(self):
        import csv as _csv
        import io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["型号", "序列号", "IP", "子网掩码", "网关", "MAC", "HTTP端口", "命令端口",
                    "固件版本", "DHCP", "已激活", "最近结果"])
        for d in DISCO.snapshot():
            w.writerow([d.get("model"), d.get("sn"), d.get("ip"), d.get("mask"), d.get("gw"),
                        d.get("mac"), d.get("httpPort"), d.get("cmdPort"), d.get("fw"),
                        "是" if d.get("dhcp") else "否", "是" if d.get("activated") else "否",
                        d.get("result", "")])
        body = ("\ufeff" + buf.getvalue()).encode("utf-8")
        return self._send(200, body, "text/csv; charset=utf-8",
                          {"Content-Disposition": 'attachment; filename="ipc_list.csv"'})

    def do_POST(self):
        path = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            body = {}
        if path == "/api/discover":
            ok, msg = DISCO.start(
                mode=body.get("mode", "mcast"),
                iface=body.get("iface") or "0.0.0.0",
                start_ip=body.get("start", ""),
                end_ip=body.get("end", ""),
                port=int(body.get("port") or SADP_PORT),
                duration=int(body.get("duration") or 5),
            )
            return self._send(200, json.dumps({"ok": ok, "msg": msg}, ensure_ascii=False))
        if path == "/api/stop":
            DISCO.stop()
            return self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
        if path == "/api/clear":
            DISCO.clear()
            return self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
        if path == "/api/action":
            return self.do_action(body)
        return self._send(404, "not found", "text/plain; charset=utf-8")

    def do_action(self, body):
        action = body.get("action")
        targets = body.get("targets") or []
        p = body.get("params") or {}
        if action == "ip":
            start = (p.get("start") or "").strip()
            step = int(p.get("step") or 1)
            ips = expand_range(start, start)[:1] or []
            if not ips:
                return self._send(200, json.dumps({"ok": False, "msg": "起始 IP 无效"}, ensure_ascii=False))
            p["newIps"] = {}
            base = [int(x) for x in start.split(".")]
            for i, ip in enumerate(targets):
                v = (base[0] << 24) | (base[1] << 16) | (base[2] << 8) | base[3]
                v += i * step
                p["newIps"][ip] = "%d.%d.%d.%d" % ((v >> 24) & 255, (v >> 16) & 255, (v >> 8) & 255, v & 255)
        elif action == "name":
            prefix = p.get("prefix") or ""
            startno = int(p.get("start") or 1)
            p["nameMap"] = {ip: "%s%02d" % (prefix, startno + i) for i, ip in enumerate(targets)}
        msg = RUNNER.run(targets, action, p, workers=int(p.get("workers") or 4))
        return self._send(200, json.dumps({"ok": True, "msg": msg}, ensure_ascii=False))


# ----------------------------------------------------------------------------
# 前端页面
# ----------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>海康 IPC 运维工具</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font:13px/1.5 "Microsoft YaHei",Arial;background:#eef1f5;color:#222;display:flex;flex-direction:column;height:100vh}
header{background:#1f2d3d;color:#fff;padding:8px 12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
header b{font-weight:600;font-size:14px;margin-right:6px}
header .grp{display:flex;gap:6px;align-items:center;background:#2a3b4e;padding:4px 8px;border-radius:4px}
select,input,button{font:13px/1.4 "Microsoft YaHei",Arial;border-radius:3px;border:1px solid #b9c4d0;padding:3px 6px;outline:none}
input[type=text],input[type=number]{background:#fff}
header input{border:1px solid #45596d;background:#1b2735;color:#fff;width:110px}
header select{border:1px solid #45596d;background:#1b2735;color:#fff}
button{cursor:pointer;background:#fff}
button.pri{background:#2f7fe0;color:#fff;border-color:#2f7fe0}
button.pri:hover{background:#2568b8}
button.warn{background:#e06a2f;color:#fff;border-color:#e06a2f}
button:disabled{opacity:.45;cursor:not-allowed}
main{flex:1;display:flex;min-height:0}
.left{flex:1;display:flex;flex-direction:column;min-width:0}
.bar{padding:6px 10px;background:#fff;border-bottom:1px solid #dde3ea;display:flex;gap:14px;align-items:center;color:#555}
.bar .num{color:#2f7fe0;font-weight:700}
.tablewrap{flex:1;overflow:auto;background:#fff;margin:8px;border:1px solid #dde3ea;border-radius:4px}
table{border-collapse:collapse;width:100%;font-size:12.5px}
th,td{border-bottom:1px solid #eef1f5;padding:5px 8px;text-align:left;white-space:nowrap}
th{background:#f6f8fb;position:sticky;top:0;color:#39485a;font-weight:600;z-index:2}
tr:hover td{background:#f4f8ff}
td.res{max-width:300px;overflow:hidden;text-overflow:ellipsis;color:#666}
td.res.ok{color:#1a7f37}td.res.err{color:#c62828}
.off{color:#bbb}
.right{width:330px;background:#fff;border-left:1px solid #dde3ea;overflow:auto;padding:10px}
.card{border:1px solid #e3e8ef;border-radius:4px;margin-bottom:10px}
.card h4{font-size:12.5px;font-weight:600;background:#f6f8fb;padding:6px 8px;border-bottom:1px solid #e3e8ef;color:#2b3a4a}
.card .body{padding:8px;display:flex;flex-direction:column;gap:6px}
.row{display:flex;gap:6px;align-items:center}
.row label{width:64px;color:#5a6976;flex:none}
.row input{flex:1;min-width:0}
footer{height:130px;background:#151e28;color:#9fb0c2;font:12px/1.5 Consolas,monospace;overflow:auto;padding:6px 10px;white-space:pre-wrap}
.tag{display:inline-block;padding:0 5px;border-radius:3px;font-size:11px}
.t-ok{background:#e6f4ea;color:#1a7f37}.t-no{background:#fdecea;color:#c62828}
.t-dh{background:#fff3e0;color:#b26a00}
</style></head><body>

<header>
  <b>海康 IPC 运维工具</b>
  <div class="grp">
    <span>网卡</span><select id="iface"></select>
  </div>
  <div class="grp">
    <span>模式</span>
    <select id="mode"><option value="mcast">组播（同网段）</option><option value="range">跨网段（IP 段）</option></select>
    <span id="rangeBox" style="display:none">
      <input id="start" type="text" placeholder="192.168.1.1" style="width:120px">
      <span>-</span>
      <input id="end" type="text" placeholder="192.168.1.254" style="width:120px">
      <span>端口</span><input id="port" type="number" value="37020" style="width:70px">
    </span>
  </div>
  <button class="pri" id="btnGo">开始搜索</button>
  <button id="btnStop" disabled>停止</button>
  <button id="btnClear">清空</button>
  <button id="btnCsv">导出台账</button>
</header>

<main>
  <div class="left">
    <div class="bar">
      <span>设备 <span class="num" id="cnt">0</span> 台</span>
      <span id="prog"></span>
      <span style="margin-left:auto" id="hint">勾选设备后在右侧批量操作</span>
    </div>
    <div class="tablewrap">
      <table>
        <thead><tr>
          <th style="width:34px"><input type="checkbox" id="ckAll"></th>
          <th>型号</th><th>IP 地址</th><th>子网掩码</th><th>网关</th>
          <th>MAC</th><th>HTTP</th><th>固件</th><th>序列号</th><th>状态</th><th style="width:260px">最近结果</th>
        </tr></thead>
        <tbody id="tb"></tbody>
      </table>
    </div>
  </div>

  <div class="right">
    <div class="card"><h4>批量改 IP</h4><div class="body">
      <div class="row"><label>起始IP</label><input id="ipStart" placeholder="192.168.1.101"></div>
      <div class="row"><label>递增</label><input id="ipStep" type="number" value="1"></div>
      <div class="row"><label>掩码</label><input id="ipMask" value="255.255.255.0"></div>
      <div class="row"><label>网关</label><input id="ipGw" placeholder="192.168.1.1"></div>
      <div class="row"><label>HTTP端口</label><input id="ipHttp" placeholder="留空不改"></div>
      <div class="row"><label>旧密码</label><input id="oldPwd" type="password" placeholder="设备当前密码"></div>
      <button class="pri" data-act="ip">改选中设备的 IP</button>
    </div></div>

    <div class="card"><h4>批量改密码</h4><div class="body">
      <div class="row"><label>旧密码</label><input id="pOld" type="password"></div>
      <div class="row"><label>新密码</label><input id="pNew" type="password"></div>
      <button class="pri" data-act="pwd">改密码</button>
    </div></div>

    <div class="card"><h4>批量改名称 / 校时</h4><div class="body">
      <div class="row"><label>名称前缀</label><input id="nPrefix" value="CAM-"></div>
      <div class="row"><label>起始序号</label><input id="nStart" type="number" value="1"></div>
      <button data-act="name">按勾选顺序命名</button>
      <button data-act="time">批量校时</button>
      <button data-act="reboot" class="warn">批量重启</button>
      <button data-act="activate">批量激活</button>
    </div></div>

    <div class="card"><h4>说明</h4><div class="body" style="color:#66707a;font-size:12px;line-height:1.7">
      改 IP 先走 SADP 通道（UDP 下发，不依赖 80 端口，Web 关掉/端口被改也能改），失败自动退回 ISAPI。<br>
      激活、重启同样优先 SADP，所以未激活设备也能处理。<br>
      跨网段搜索需要三层路由可达，端口默认 37020；同时发 inquiry 和 inquiry_v32，老固件才搜得到。<br>
      改 IP 后设备会换地址，建议先小批量试 1～2 台。
    </div></div>
  </div>
</main>

<footer id="log"></footer>

<script>
let lastLog = 0, sel = new Set(), devs = [], ifaceLoaded = false, timer = null;

function $(id){return document.getElementById(id)}
function esc(s){return (s||'').replace(/[&<>]/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}

$('mode').onchange = e => {
  $('rangeBox').style.display = e.target.value === 'range' ? '' : 'none';
};
$('btnGo').onclick = async () => {
  const body = {mode:$('mode').value, iface:$('iface').value,
    start:$('start').value, end:$('end').value, port:$('port').value, duration:6};
  $('btnGo').disabled = true; $('btnStop').disabled = false;
  const r = await fetch('/api/discover', {method:'POST', body:JSON.stringify(body)});
  const j = await r.json();
  if(!j.ok){ $('btnGo').disabled = false; $('btnStop').disabled = true; alert(j.msg); }
};
$('btnStop').onclick = async () => { await fetch('/api/stop', {method:'POST'}); };
$('btnClear').onclick = async () => {
  if(!confirm('清空当前设备列表？')) return;
  sel.clear(); await fetch('/api/clear', {method:'POST'}); poll();
};
$('btnCsv').onclick = () => { location.href = '/api/export.csv'; };

document.querySelectorAll('[data-act]').forEach(b => b.onclick = async () => {
  const act = b.dataset.act;
  const targets = [...sel];
  if(!targets.length) return alert('请先勾选设备');
  const oldPwd = ($('oldPwd').value || $('pOld').value || '');
  const p = {user:'admin', oldpwd:oldPwd, workers:4};
  let tip = '';
  if(act === 'ip'){
    p.start = $('ipStart').value.trim(); p.step = $('ipStep').value || 1;
    p.mask = $('ipMask').value.trim(); p.gw = $('ipGw').value.trim();
    if($('ipHttp').value) p.httpPort = $('ipHttp').value;
    if(!p.start || !p.mask) return alert('起始 IP 和掩码必填');
    tip = '给 ' + targets.length + ' 台设备改 IP，从 ' + p.start + ' 起递增？';
  } else if(act === 'pwd'){
    p.newpwd = $('pNew').value;
    if(!p.newpwd) return alert('新密码必填');
    tip = '给 ' + targets.length + ' 台设备改密码？';
  } else if(act === 'name'){
    p.prefix = $('nPrefix').value; p.start = $('nStart').value || 1;
    tip = '按勾选顺序命名为 ' + p.prefix + p.start + ' 起？';
  } else if(act === 'reboot'){
    tip = '让 ' + targets.length + ' 台设备重启？';
  } else if(act === 'activate'){
    p.newpwd = prompt('给未激活设备设置初始密码（8~16 位，至少含字母+数字或大写+小写）');
    if(!p.newpwd) return;
    tip = '激活 ' + targets.length + ' 台设备？密码会写进设备，请记好';
  } else {
    tip = '对 ' + targets.length + ' 台设备执行 ' + act + '？';
  }
  if(!confirm(tip)) return;
  b.disabled = true;
  const r = await fetch('/api/action', {method:'POST', body:JSON.stringify({action:act, targets, params:p})});
  const j = await r.json(); b.disabled = false;
  if(!j.ok) alert(j.msg || '失败');
  poll();
});

$('ckAll').onchange = e => {
  devs.forEach(d => { if(e.target.checked) sel.add(d.ip); else sel.delete(d.ip); });
  render();
};

async function poll(){
  try{
    const r = await fetch('/api/state?since=' + lastLog);
    const j = await r.json();
    devs = j.devices;
    if(!ifaceLoaded && j.ips.length){
      ifaceLoaded = true;
      $('iface').innerHTML = ['0.0.0.0', ...j.ips].map(ip=>
        '<option value="'+ip+'">'+(ip==='0.0.0.0'?'全部网卡':ip)+'</option>').join('');
    }
    $('cnt').textContent = devs.length;
    $('btnStop').disabled = !j.running;
    if(j.running) $('btnGo').disabled = true; else $('btnGo').disabled = false;
    $('prog').textContent = j.progress.total ? (j.progress.mode + '：已发 ' + j.progress.sent + ' / ' + j.progress.total) : j.progress.mode;
    render();
    if(j.logs.length){
      lastLog = j.logs[j.logs.length-1].id;
      $('log').textContent += j.logs.map(x=>'['+x.t+'] '+x.m+'\n').join('');
      $('log').scrollTop = $('log').scrollHeight;
    }
  }catch(e){}
}
function render(){
  const tb = $('tb');
  tb.innerHTML = devs.map(d => {
    const on = sel.has(d.ip) ? 'checked' : '';
    const st = d.activated ? '<span class="tag t-ok">已激活</span>' : '<span class="tag t-no">未激活</span>';
    const dh = d.dhcp ? ' <span class="tag t-dh">DHCP</span>' : '';
    const cls = (d.result||'').indexOf('✘') === 0 ? 'err' : ((d.result||'').indexOf('✔') === 0 ? 'ok' : '');
    return '<tr><td><input type="checkbox" data-ip="'+esc(d.ip)+'" '+on+'></td>'
      + '<td>'+esc(d.model)+'</td><td><b>'+esc(d.ip)+'</b></td><td>'+esc(d.mask)+'</td>'
      + '<td>'+esc(d.gw)+'</td><td>'+esc(d.mac)+'</td><td>'+esc(d.httpPort)+'</td>'
      + '<td>'+esc(d.fw)+'</td><td style="color:#7b8794">'+esc(d.sn)+'</td>'
      + '<td>'+st+dh+'</td><td class="res '+cls+'" title="'+esc(d.result)+'">'+esc(d.result||'')+'</td></tr>';
  }).join('');
  tb.querySelectorAll('input[type=checkbox]').forEach(ck => {
    ck.onchange = e => {
      if(e.target.checked) sel.add(e.target.dataset.ip); else sel.delete(e.target.dataset.ip);
      $('hint').textContent = '已勾选 ' + sel.size + ' 台';
    };
  });
  $('hint').textContent = sel.size ? '已勾选 ' + sel.size + ' 台' : '勾选设备后在右侧批量操作';
}
poll(); timer = setInterval(poll, 1200);
</script></body></html>
"""


def main():
    port = APP_PORT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except Exception:
            pass
    print("=" * 56)
    print(" 海康 IPC 运维工具 v%s" % VERSION)
    print(" 本机网卡: %s" % (", ".join(local_ips()) or "未识别"))
    print(" 打开浏览器: http://127.0.0.1:%d" % port)
    print(" 关闭本窗口即退出")
    print("=" * 56)
    try:
        threading.Timer(1.0, lambda: webbrowser.open("http://127.0.0.1:%d" % port)).start()
    except Exception:
        pass
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("退出")


if __name__ == "__main__":
    main()
