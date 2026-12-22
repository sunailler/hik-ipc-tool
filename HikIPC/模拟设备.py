#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
模拟一台海康摄像机（没有真机时用来验证工具链路）

  python 模拟设备.py [绑定IP] [HTTP端口]
  默认 127.0.0.2 / 18080

它做两件事：
  1. 监听 UDP 37020，收到 SADP 探测包后回一条标准 ProbeMatch XML
  2. 监听 HTTP，支持 ISAPI 的 Digest 认证，能响应
     GET  /ISAPI/System/deviceInfo
     GET  /ISAPI/System/Network/interfaces/1
     PUT  /ISAPI/System/Network/interfaces/1   （会把内存里的 IP 改成请求里的）
     PUT  /ISAPI/System/time
     PUT  /ISAPI/Security/users/1
     PUT  /ISAPI/System/deviceInfo
默认账号 admin / Admin12345
"""

import base64
import hashlib
import json
import re
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE = {
    "ip": "127.0.0.2",
    "mask": "255.255.255.0",
    "gw": "127.0.0.1",
    "name": "MOCK-CAM-01",
    "sn": "DS-2CD3T46WDV3-I320240101AACHK000001",
    "model": "DS-2CD3T46WDV3-I3",
    "fw": "V5.7.3 build 210508",
    "user": "admin",
    "pwd": "Admin12345",
    "realm": "DS-2CD3T46WDV3-I3",
    "nonce": "6f1a9c2d4e8b7f30",
}

PROBE_MATCH = """<?xml version="1.0" encoding="UTF-8"?>
<ProbeMatch>
<Uuid>{uuid}</Uuid><Types>inquiry</Types>
<DeviceType>147984</DeviceType>
<DeviceDescription>{model}</DeviceDescription>
<DeviceSN>{sn}</DeviceSN>
<CommandPort>8000</CommandPort>
<HttpPort>{http_port}</HttpPort>
<MAC>44-19-b6-0a-1c-3d</MAC>
<IPv4Address>{ip}</IPv4Address>
<IPv4SubnetMask>{mask}</IPv4SubnetMask>
<IPv4Gateway>{gw}</IPv4Gateway>
<IPv6Address>::</IPv6Address><IPv6Gateway>::</IPv6Gateway><IPv6MaskLen>64</IPv6MaskLen>
<DHCP>false</DHCP>
<AnalogChannelNum>0</AnalogChannelNum><DigitalChannelNum>1</DigitalChannelNum>
<SoftwareVersion>{fw}</SoftwareVersion>
<DSPVersion>V7.3 build 210507</DSPVersion>
<Activated>true</Activated>
<PasswordResetAbility>true</PasswordResetAbility>
<DeviceLock>false</DeviceLock>
<BootTime>2026-12-20 08:00:00</BootTime>
</ProbeMatch>"""


def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


def _tag(txt, name):
    m = re.search(r"<%s>(.*?)</%s>" % (name, name), txt, re.S)
    return m.group(1).strip() if m else ""


def udp_server(bind_ip, port=37020, http_port=18080):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((bind_ip, port))
    print("[SADP] 监听 %s:%d，等待探测包…" % (bind_ip, port))
    while True:
        try:
            data, addr = s.recvfrom(4096)
        except OSError:
            continue
        txt = data.decode("utf-8", "ignore")
        if "<Probe>" not in txt:
            continue
        types = _tag(txt, "Types").lower()
        uid = _tag(txt, "Uuid") or "00000000-0000-0000-0000-000000000000"

        # ---- 下发类：update / activate / reboot ----
        if types in ("update", "activate", "reboot"):
            pwd = _tag(txt, "Password")
            print("[SADP] 收到 %s from %s:%d pwd=%s" %
                  (types, addr[0], addr[1], "***" if pwd else ""))
            if types == "update":
                if pwd != STATE["pwd"]:
                    s.sendto(b"<?xml version=\"1.0\" encoding=\"utf-8\"?><ResponseStatus>"
                             b"<Result>denied</Result></ResponseStatus>", (addr[0], addr[1]))
                    continue
                ip = _tag(txt, "IPv4Address")
                mask = _tag(txt, "IPv4SubnetMask")
                gw = _tag(txt, "IPv4Gateway")
                if ip:
                    STATE["ip"] = ip
                if mask:
                    STATE["mask"] = mask
                if gw:
                    STATE["gw"] = gw
                print("[SADP] 改 IP → %s / %s / %s" % (STATE["ip"], STATE["mask"], STATE["gw"]))
                s.sendto(b"<?xml version=\"1.0\" encoding=\"utf-8\"?><ResponseStatus>"
                         b"<Result>success</Result></ResponseStatus>", (addr[0], addr[1]))
                continue
            if types == "reboot":
                print("[SADP] 重启（模拟）")
                s.sendto(b"<?xml version=\"1.0\" encoding=\"utf-8\"?><ResponseStatus>"
                         b"<Result>success</Result></ResponseStatus>", (addr[0], addr[1]))
                continue
            # activate：密码至少要 8 位
            if len(pwd) < 8:
                res = b"riskpassword"
            else:
                STATE["pwd"] = pwd
                res = b"success"
                print("[SADP] 激活，密码设为 %s" % pwd)
            s.sendto(b"<?xml version=\"1.0\" encoding=\"utf-8\"?><ResponseStatus><Result>"
                     + res + b"</Result></ResponseStatus>", (addr[0], addr[1]))
            continue

        # ---- 搜索类：inquiry / inquiry_v32 ----
        print("[SADP] 收到 %s from %s:%d，回包" % (types or "?", addr[0], addr[1]))
        body = PROBE_MATCH.format(uuid=uid, model=STATE["model"], sn=STATE["sn"],
                                  http_port=http_port, ip=STATE["ip"],
                                  mask=STATE["mask"], gw=STATE["gw"], fw=STATE["fw"])
        s.sendto(body.encode("utf-8"), (addr[0], addr[1]))


class H(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        pass

    def _xml(self, code, body):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _auth_ok(self):
        h = self.headers.get("Authorization", "")
        if not h.startswith("Digest "):
            return False
        d = dict(re.findall(r'(\w+)="?([^",]+)"?', h[7:]))
        ha1 = md5("%s:%s:%s" % (STATE["user"], STATE["realm"], STATE["pwd"]))
        ha2 = md5("%s:%s" % (self.command, d.get("uri", self.path)))
        if d.get("qop") == "auth":
            want = md5("%s:%s:%s:%s:auth:%s" % (ha1, STATE["nonce"], d.get("nc", ""),
                                                d.get("cnonce", ""), ha2))
        else:
            want = md5("%s:%s:%s" % (ha1, STATE["nonce"], ha2))
        return want == d.get("response")

    def _need_auth(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate",
                         'Digest qop="auth", realm="%s", nonce="%s", stale="FALSE"'
                         % (STATE["realm"], STATE["nonce"]))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._auth_ok():
            return self._need_auth()
        if self.path.startswith("/ISAPI/System/deviceInfo"):
            return self._xml(200, """<?xml version="1.0" encoding="UTF-8"?>
<DeviceInfo version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<deviceName>%s</deviceName><deviceID>%s</deviceID><model>%s</model>
<serialNumber>%s</serialNumber><firmwareVersion>%s</firmwareVersion>
<firmwareReleasedDate>build 210507</firmwareReleasedDate>
</DeviceInfo>""" % (STATE["name"], STATE["sn"], STATE["model"], STATE["sn"], STATE["fw"]))
        if self.path.startswith("/ISAPI/System/Network/interfaces/1"):
            return self._xml(200, """<?xml version="1.0" encoding="UTF-8"?>
<NetworkInterface version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<id>1</id><IPAddress><ipVersion>v4</ipVersion><addressingType>static</addressingType>
<ipAddress>%s</ipAddress><subnetMask>%s</subnetMask>
<DefaultGateway><ipAddress>%s</ipAddress></DefaultGateway></IPAddress>
</NetworkInterface>""" % (STATE["ip"], STATE["mask"], STATE["gw"]))
        return self._xml(404, "<ResponseStatus><statusCode>4</statusCode>"
                              "<statusString>Invalid Operation</statusString></ResponseStatus>")

    def do_PUT(self):
        if not self._auth_ok():
            return self._need_auth()
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8", "ignore")
        if "/Network/interfaces/1" in self.path:
            ip = re.search(r"<ipAddress>(.*?)</ipAddress>", body)
            mask = re.search(r"<subnetMask>(.*?)</subnetMask>", body)
            gw = re.search(r"<ipAddress>(.*?)</ipAddress>", body)
            gws = re.findall(r"<ipAddress>(.*?)</ipAddress>", body)
            if ip:
                STATE["ip"] = ip.group(1)
            if mask:
                STATE["mask"] = mask.group(1)
            if len(gws) >= 2:
                STATE["gw"] = gws[1]
            print("[ISAPI] 收到改 IP：%s / %s / %s" % (STATE["ip"], STATE["mask"], STATE["gw"]))
            return self._xml(200, '<ResponseStatus><statusCode>1</statusCode>'
                                  '<statusString>OK</statusString></ResponseStatus>')
        if "/System/time" in self.path:
            t = re.search(r"<localTime>(.*?)</localTime>", body)
            print("[ISAPI] 校时：%s" % (t.group(1) if t else "?"))
            return self._xml(200, "<ResponseStatus><statusCode>1</statusCode></ResponseStatus>")
        if "/Security/users/1" in self.path:
            p = re.search(r"<password>(.*?)</password>", body)
            if p:
                STATE["pwd"] = p.group(1)
                print("[ISAPI] 密码已改为 %s" % STATE["pwd"])
            return self._xml(200, "<ResponseStatus><statusCode>1</statusCode></ResponseStatus>")
        if "/System/deviceInfo" in self.path:
            nm = re.search(r"<deviceName>(.*?)</deviceName>", body)
            if nm:
                STATE["name"] = nm.group(1)
                print("[ISAPI] 名称改为 %s" % STATE["name"])
            return self._xml(200, "<ResponseStatus><statusCode>1</statusCode></ResponseStatus>")
        return self._xml(200, "<ResponseStatus><statusCode>1</statusCode></ResponseStatus>")


def main():
    bind_ip = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.2"
    http_port = int(sys.argv[2]) if len(sys.argv) > 2 else 18080
    STATE["ip"] = bind_ip
    threading.Thread(target=udp_server, args=(bind_ip, 37020, http_port), daemon=True).start()
    print("[HTTP] ISAPI 监听 %s:%d  账号 %s / %s" %
          (bind_ip, http_port, STATE["user"], STATE["pwd"]))
    ThreadingHTTPServer((bind_ip, http_port), H).serve_forever()


if __name__ == "__main__":
    main()
