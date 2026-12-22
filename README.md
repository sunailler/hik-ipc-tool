# Hik IPC Tool — 海康摄像机批量运维工具

自研的海康（Hikvision）IPC 搜索与批量配置工具，目标是替代 `SADPTool + 网页逐台点` 的流程：
**一次搜出全网段的海康设备，勾一批一次改完。**

不反编译、不打包厂商 DLL，全部按公开协议（SADP over UDP + ISAPI over HTTP Digest）独立实现。

包含两个版本：

| 版本 | 目录 | 形态 | 状态 |
|---|---|---|---|
| Windows | [`HikIPC/`](HikIPC/) | 单文件 Python + 本地网页 UI，免 pip | v0.1.0 可用 |
| Android | [`IpcTool/`](IpcTool/) | 原生 App（Kotlin，无第三方依赖） | v0.1.0 demo |

适配器设计上留了口子：接大华/宇视时只需在批量引擎里按品牌分派，UI 与并发逻辑不动。

---

## 功能

- **设备发现**
  - 同网段：SADP 组播 `239.255.255.250:37020`
  - **跨网段**：按 IP 段对每个地址单播探测 `<IP>:37020`，只要三层可达就能搜到（不需要同一交换机）
- **批量配置**（先勾设备，再一次下发）
  - 改 IP / 掩码 / 网关 / HTTP 端口（起始 IP + 递增步长，按勾选顺序分配）
  - 改名称（前缀 + 起始序号）
  - 校时（用手上这台机器的时间，+08:00）
  - 改密码 / 重启 / 激活（Windows 版）
- **台账**：导出 CSV（带 BOM，Excel 直接打开不乱码）
- 并发执行，结果逐台回写表格（`✔` / `✘` + 原因）

---

## 协议实现要点

| 环节 | 实现 |
|---|---|
| 设备发现 | SADP：XML over UDP，`<Probe><Uuid>…</Uuid><Types>inquiry</Types></Probe>` |
| 设备信息 | 回包 `<ProbeMatch>`：DeviceDescription / DeviceSN / MAC / IPv4Address / IPv4SubnetMask / IPv4Gateway / DHCP / HttpPort / Activated |
| 配置下发 | ISAPI over HTTP + Digest 认证（MD5 / qop=auth） |
| 改 IP | `GET /ISAPI/System/Network/interfaces/1` → 只改 v4 段 → `PUT` 回整份；失败退回最小报文 |
| 改名 | `PUT /ISAPI/System/deviceInfo` |
| 校时 | `PUT /ISAPI/System/time`，`timeMode=manual` |
| 改密码 | `PUT /ISAPI/Security/users/1` |
| 激活 | `POST /ISAPI/System/activate` |

改 IP 采取「读回—就地改—回写」而不是硬拼最小报文，是为了保留设备原有的 IPv6、MTU 等节点，避免部分固件直接返回 400。

---

## Windows 版

```bat
:: 装 Python 3.8+ 后
启动.bat
:: 或
python HikIPC\hik_ipc_tool.py
```

浏览器自动打开 `http://127.0.0.1:8765`。左侧设备表，右侧批量面板，底部日志。

无真机时先跑模拟设备验证链路：

```bash
python HikIPC\模拟设备.py 127.0.0.2 18080
```

然后在工具里用「跨网段」搜 `127.0.0.2` ~ `127.0.0.2`，账号 `admin` / `Admin12345`。

排错、已知坑（含 Windows UDP `SIO_UDP_CONNRESET`）见 [`HikIPC/README.md`](HikIPC/README.md)。

---

## Android 版（demo）

原生 `Activity` + 代码建 UI，无 androidx、无第三方库，`minSdk 26` / `targetSdk 34`。

已实现：组播搜索、跨网段段扫、批量改 IP、批量改名、批量校时、设备详情。

### 编译

用 Android Studio 直接打开 `IpcTool/`（`local.properties` 未纳入版本库，IDE 会自动生成并指向本机 SDK），Sync 后 Run 即可。

命令行方式（需 JDK 17 + Android SDK 34 + Gradle 8.7）：

```bash
cd IpcTool
gradle wrapper      # 首次生成 gradle wrapper
./gradlew assembleDebug
# 产物：app/build/outputs/apk/debug/app-debug.apk
```

### 手机端注意

- 已申请 `CHANGE_WIFI_MULTICAST_STATE` 并持有 `MulticastLock`，否则安卓收不到 `239.255.255.250` 的回包
- 部分国产 ROM 需要单独允许「局域网 / WLAN 辅助」权限
- 跨网段扫描要求手机到目标网段三层可达
- 单次段扫上限 1024 个地址（移动端限制，避免卡死）
- 改 IP 后设备地址已变，需重新搜索才能继续操作

---

## 目录结构

```
HikIPC/                  Windows 版（单文件 Python）
  hik_ipc_tool.py        主程序：SADP 发现 + ISAPI + 批量引擎 + 本地 Web UI
  模拟设备.py            无真机联调用的 mock 摄像机
  启动.bat               Windows 启动脚本
  README.md              详细使用说明与排错
IpcTool/                 Android 版
  app/src/main/java/com/cxwl/ipctool/
    Sadp.kt              SADP 组播/单播发现 + ProbeMatch 解析
    Isapi.kt             ISAPI Digest：改 IP / 改名 / 校时 / 改密码
    MainActivity.kt      全部界面与批量操作
```

---

## 已知限制

- 只做了海康；大华（DHDiscovery）、宇视（私有 UDP 发现）尚未接入
- 没有预览抓图、OSD 文字批量下发
- 未激活设备的完整「激活 + 设初始密码」链路尚未按现场固件调通
- 改 IP 后不自动复探
- 跨网段速度取决于路由与防火墙，VPN 链路上不要扫大段

## 路线图

- [ ] 适配层抽象（`IIpcAdapter`），接入大华、宇视
- [ ] 多品牌混合搜索（一次扫描同时出多个品牌的结果）
- [ ] 预览抓图、OSD 文字批量下发
- [ ] Android 版补齐改密码、CSV 导出、未激活设备激活

---

## 免责声明

本项目为独立实现，未使用、未反编译任何厂商闭源组件（HCNetSDK / SADPTool）。仅在你拥有或获授权管理的设备上使用；批量改 IP 前建议先小批量验证，并记录原 IP 以便回退。
