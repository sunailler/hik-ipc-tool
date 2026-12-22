# Hik IPC Tool — 海康摄像机批量运维工具

自研的海康（Hikvision）IPC 搜索与批量配置工具，目标是替代 `SADPTool + 网页逐台点` 的流程：
**一次搜出全网段的海康设备，勾一批一次改完。**

不反编译、不打包厂商 DLL，全部按公开协议（SADP over UDP + ISAPI over HTTP Digest）独立实现。

包含两个版本：

| 版本 | 目录 | 形态 | 状态 |
|---|---|---|---|
| Windows | [`HikIPC/`](HikIPC/) | 单文件 Python + 本地网页 UI，免 pip | v0.2.0 可用 |
| Android | [`IpcTool/`](IpcTool/) | 原生 App（Kotlin，无第三方依赖） | v0.2.0 demo |

适配器设计上留了口子：接大华/宇视时只需在批量引擎里按品牌分派，UI 与并发逻辑不动。

---

## 功能

- **设备发现**
  - 同网段：SADP 组播 `239.255.255.250:37020`
  - **跨网段**：按 IP 段对每个地址单播探测 `<IP>:37020`，只要三层可达就能搜到（不需要同一交换机）
  - `inquiry` + `inquiry_v32` 双报文同发，解决老固件「ping 得通却搜不到」
- **批量配置**（先勾设备，再一次下发）
  - 改 IP / 掩码 / 网关 / HTTP 端口：**SADP 下发优先，ISAPI 兜底**
  - 改名称（前缀 + 起始序号）、校时（+08:00）
  - 改密码、重启、激活（重启/激活同样 SADP 优先）
- **台账**：导出 CSV（带 BOM，Excel 直接打开不乱码）
- 并发执行，结果逐台回写表格（`✔` / `✘` + 原因）

---

## 协议实现要点

| 环节 | 实现 |
|---|---|
| 设备发现 | SADP：XML over UDP，`<Probe><Uuid>…</Uuid><Types>inquiry / inquiry_v32</Types></Probe>` |
| 设备信息 | 回包 `<ProbeMatch>`：DeviceDescription / DeviceSN / MAC / IPv4Address / IPv4SubnetMask / IPv4Gateway / DHCP / HttpPort / Activated |
| 改 IP（主通道） | SADP 下发 `<Types>update</Types>` + MAC / Password / IPv4Address / IPv4SubnetMask / IPv4Gateway / DHCP，设备回 `<Result>` |
| 改 IP（备通道） | ISAPI：`GET /ISAPI/System/Network/interfaces/1` → 只改 v4 段 → `PUT` 回整份；失败退回最小报文 |
| 激活 | SADP `<Types>activate</Types>`，失败退 `POST /ISAPI/System/activate` |
| 重启 | SADP `<Types>reboot</Types>`，失败退 `PUT /ISAPI/System/reboot` |
| 改名 | `PUT /ISAPI/System/deviceInfo` |
| 校时 | `PUT /ISAPI/System/time`，`timeMode=manual` |
| 改密码 | `PUT /ISAPI/Security/users/1` |

### 为什么改 IP 要两条通道

只走 ISAPI 有三个绕不开的短板：设备 HTTP 端口被改过、Web 服务被关、设备还没激活——三种情况都改不了。
SADP 下发走 UDP 37020，不依赖 HTTP，未激活设备和关掉 Web 的设备也能改；
但它对个别固件不支持（回 `notsupport`），所以保留 ISAPI 作为兜底。

SADP 下发用**临时端口**收发（设备把回包发回源端口），因此和官方 SADPTool 同时开着也不打架。

ISAPI 改 IP 采取「读回—就地改—回写」而不是硬拼最小报文，是为了保留设备原有的 IPv6、MTU 等节点，避免部分固件直接返回 400。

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
模拟设备会应答 `inquiry` / `inquiry_v32`，也会处理 `update` / `activate` / `reboot` 并从内存改状态，离线可走完双通道全流程。

排错、已知坑（含 Windows UDP `SIO_UDP_CONNRESET`）见 [`HikIPC/README.md`](HikIPC/README.md)。

---

## Android 版（demo）

原生 `Activity` + 代码建 UI，无 androidx、无第三方库，`minSdk 26` / `targetSdk 34`。

已实现：组播搜索、跨网段段扫、批量改 IP（SADP+ISAPI 双通道）、批量改名、批量校时、
批量重启、批量激活、设备详情。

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
- 面板需要填「设备密码」才会走 SADP 通道，密码错会自动回退 ISAPI 并把两条路的结果都显示出来

---

## 目录结构

```
HikIPC/                  Windows 版（单文件 Python）
  hik_ipc_tool.py        主程序：SADP 发现 + SADP 下发 + ISAPI + 批量引擎 + 本地 Web UI
  模拟设备.py            无真机联调用的 mock 摄像机（发现 + update/activate/reboot）
  启动.bat               Windows 启动脚本
  README.md              详细使用说明与排错
IpcTool/                 Android 版
  app/src/main/java/com/cxwl/ipctool/
    Sadp.kt              SADP 发现：临时端口 + 绑网卡 + 双报文 + ProbeMatch 解析
    SadpConfig.kt        SADP 下发：update / activate / reboot + 结果码映射
    Isapi.kt             ISAPI Digest：改 IP / 改名 / 校时 / 改密码
    MainActivity.kt      全部界面与批量操作
```

---

## 已知限制

- 只做了海康；大华（DHIP/多播发现）、宇视（ONVIF WS-Discovery）尚未接入
- 没有预览抓图、OSD 文字批量下发
- 改 IP 后不自动复探
- 跨网段速度取决于路由与防火墙，VPN 链路上不要扫大段

## 路线图

- [x] 改 IP 双通道（SADP + ISAPI）
- [x] SADP 激活 / 重启
- [ ] 适配层抽象（`IIpcAdapter`），接入大华、宇视
- [ ] 多品牌混合搜索（一次扫描同时出多个品牌的结果）
- [ ] 预览抓图、OSD 文字批量下发
- [ ] Android 版补齐改密码、CSV 导出

## 更新日志

**v0.2.0**
- 改 IP：SADP 下发优先，ISAPI 兜底（Windows + Android 同步）
- 新增 SADP 激活 / 重启，未激活设备也能处理
- 探测包改为 `inquiry` + `inquiry_v32` 双发
- Android：`Sadp.kt` 重写为临时端口 + 绑指定网卡；新增 `SadpConfig.kt`；界面新增「激活」「重启」
- 模拟设备支持 `update` / `activate` / `reboot`，离线可验证双通道

**v0.1.0**
- 首个版本：SADP 组播/跨网段搜索、ISAPI 改 IP/改名/校时/改密码/激活/重启、CSV 台账

---

## 免责声明

本项目为独立实现，未使用、未反编译任何厂商闭源组件（HCNetSDK / SADPTool）。仅在你拥有或获授权管理的设备上使用；批量改 IP 前建议先小批量验证，并记录原 IP 以便回退。
