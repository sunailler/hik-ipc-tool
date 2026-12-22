# 海康 IPC 运维工具 v0.2.0

自研的海康摄像机批量搜索与配置工具。目的是替代 `SADPTool + 网页逐台点` 的流程：
**一台机器上搜出全网段的海康设备，勾一批一次改完。**

纯 Python 标准库，不需要 pip 装任何东西，不需要 SDK DLL。

---

## 一、怎么跑

1. 装 Python 3.8 以上（勾选 `Add python.exe to PATH`）
2. 双击 `启动.bat`
3. 浏览器自动打开 `http://127.0.0.1:8765`，没自动开就手动输这个地址
4. 关掉黑色命令行窗口就退出

不想用 bat 也行：`python hik_ipc_tool.py`，第二个参数可以改端口，如 `python hik_ipc_tool.py 9000`

---

## 二、搜索

### 组播（同网段，秒出结果）
- 发探测包到 `239.255.255.250:37020`
- 只有跟本机在同一广播域的设备会回
- 顶部“网卡”选到对的那块，有多网卡（有线+无线+虚拟网卡）时必须选对，否则收不到回包
- 虚拟网卡（VMware / Hyper-V / 向日葵）会干扰，收不到就先禁用它们

### 跨网段（IP 段，靠三层路由）
- 填起始 IP 和结束 IP，工具对每个地址**单播发探测包**到 `<IP>:37020`
- 只要本机能 `ping` 通目标网段（三层可达），就能搜到，不需要在同一交换机
- 一次最多 65536 个地址；255 台大约 3 秒发完，再等 2～3 秒收回包
- 几点必须知道：
  - 设备回包是**单播**回本机，所以中间防火墙要放行 UDP 37020 双向
  - 目标网段如果是纯二层隔离（VLAN 不通路由），搜不到，这不是工具的问题
  - 端口默认 37020，个别定制固件改过端口才需要动这里

### v0.2 起：两种探测包一起发
`inquiry` 和 `inquiry_v32` 都发一遍。部分老固件（尤其是 5.5 之前的）只认 `inquiry_v32`，
只发 `inquiry` 的症状就是**能 ping 通、就是搜不出来**。多一个包没有副作用。

### 搜不到时按这个顺序查
1. 网卡选错了（最常见）
2. Windows 防火墙拦了 python.exe，先临时关掉或加白名单
3. 本机跟设备不在一个网段，又没填 IP 段
4. 设备没上电、PoE 没供上、网线不通
5. `SADPTool` 正开着占用了 37020 端口 → 关掉它。工具检测到端口占用会自动退回随机端口，此时组播回包会收不全，跨网段单播不受影响

---

## 三、批量配置

右侧面板，先勾设备（表头可全选），再点按钮。

| 功能 | 说明 |
|---|---|
| 批量改 IP | 起始 IP + 递增步长，按勾选顺序依次分配；可同时改掩码、网关、HTTP 端口 |
| 批量改密码 | 需要填旧密码；走 ISAPI，新密码要满足海康强度策略（8～16 位，大小写+数字+符号至少两类） |
| 批量改名称 | 前缀 + 起始序号，如 `CAM-` + 07 → `CAM-07`，按勾选顺序排 |
| 批量校时 | 用运行工具的这台电脑的时间下发，时区 +08:00 |
| 批量重启 | SADP 优先，失败退回 ISAPI |
| 批量激活 | SADP 通道，给未激活设备设初始密码 |

执行是并发的（默认 4 路），每台的结果直接写回表格“最近结果”列，`✔` 成功 `✘` 失败并带原因。

### v0.2 的核心变化：改 IP 走 SADP 双通道

以前只走 ISAPI（HTTP），有三个绕不开的问题：设备 HTTP 端口改过、Web 服务关了、设备还没激活，都改不了。
现在：

1. **先走 SADP 下发**（UDP 37020）：报文 `<Types>update</Types>` 带 MAC + 密码 + 新 IP/掩码/网关，
   设备回 `<Result>success</Result>` 就算成。不依赖 HTTP 端口，未激活设备、Web 关掉的设备都能改。
2. **失败自动退回 ISAPI**：GET 整份 `interfaces/1` → 原地改 v4 段 → PUT 回去，兼容性最好；
   读回失败再退最小报文。
3. 两条都失败才报错，结果列会把两边的原因都写出来，例如
   `✘ 设备拒绝：密码错误或权限不足 / 改 IP 失败：最简报文失败(401 )`

SADP 下发用的是**临时端口**收发（设备把回包发回源端口），所以 SADPTool 同时开着也不打架。
错误码已翻译成人话：`denied` 密码错/权限不足、`failure` 参数没被接受（网段/掩码/网关不合法）、
`riskpassword` 密码强度不足、`notsupport` 该固件不支持下发（回去走 ISAPI）。

**改 IP 的注意事项**
- 改完设备立刻换地址，表格里的 IP 是改之前搜到的，**要重新搜一次**才能看到新地址
- 建议先拿 1～2 台试，确认网段不冲突再批量

---

## 四、台账

点“导出台账”，得到 `ipc_list.csv`，带 BOM，Excel 双击直接开不乱码：
型号、序列号、IP、掩码、网关、MAC、HTTP 端口、命令端口、固件版本、DHCP、是否激活、最近结果。

---

## 五、没有真机怎么验证

带了一个模拟设备，用来验证链路通不通：

```
python 模拟设备.py 127.0.0.2 18080
```

它会：
- 监听 UDP 37020，收到 `inquiry` / `inquiry_v32` 回标准 ProbeMatch
- 收到 `update` / `activate` / `reboot` 就按报文改内存状态，并回 `<Result>success|denied|riskpassword</Result>`
- 起一个 ISAPI 服务（Digest 认证），支持查设备信息、改 IP、改名、校时、改密码

然后在工具里用「跨网段」搜 `127.0.0.2` ~ `127.0.0.2`，账号 `admin` / `Admin12345`，就能走完整个流程。

如果 `127.0.0.2` 起不来（有些环境没有 loopback 别名），换 `127.0.0.1` 加另一个 HTTP 端口即可。

---

## 六、技术要点（后面加品牌直接照着扩）

| 环节 | 实现 |
|---|---|
| 设备发现 | SADP：XML over UDP，探测包 `<Probe><Uuid>..</Uuid><Types>inquiry / inquiry_v32</Types></Probe>` |
| 设备信息 | 回包 `ProbeMatch`：DeviceDescription/DeviceSN/MAC/IPv4Address/IPv4SubnetMask/IPv4Gateway/DHCP/HttpPort/Activated |
| 改 IP（主） | SADP `<Types>update</Types>` + MAC/Password/IPv4Address/IPv4SubnetMask/IPv4Gateway/DHCP，回 `<Result>` |
| 改 IP（备） | ISAPI：`GET /ISAPI/System/Network/interfaces/1` → 改 v4 段 → `PUT` 回整份 |
| 激活 | SADP `<Types>activate</Types>`，失败退 `POST /ISAPI/System/activate` |
| 重启 | SADP `<Types>reboot</Types>`，失败退 `PUT /ISAPI/System/reboot` |
| 改名 | `PUT /ISAPI/System/deviceInfo` |
| 校时 | `PUT /ISAPI/System/time`，`timeMode=manual` |
| 改密码 | `PUT /ISAPI/Security/users/1` |

要接大华/宇视，只需要在 `Runner` 里按品牌分派到不同的适配器类，UI 和批量引擎不用动。

---

## 七、已知限制

- 只支持海康；大华、宇视还没接（下一版接大华 DHIP + 宇视 ONVIF/WS-Discovery）
- 没有预览抓图（要引 HCNetSDK 或走 ISAPI 的 snapshot 接口）
- 改 IP 后不会自动复探，需要手动再搜一次
- 跨网段速度取决于路由和防火墙，公网/VPN 链路上不要扫大段

---

## 八、Windows 上的两个坑（都已经处理）

1. UDP 单播扫 IP 段时，目标端口没开，对方交换机会回 ICMP 端口不可达。
   Windows 默认会把下一次 `recv` 变成 `WSAECONNRESET(10054)` 异常。
   代码里用 `SIO_UDP_CONNRESET` 关掉这个行为，扫整段不会中途异常退出。
2. 37020 被 SADPTool 占用时 bind 会失败。发现层会自动退回随机端口；
   SADP 下发层本来就固定用临时端口，不受影响。

---

## 更新日志

**v0.2.0**
- 改 IP 改为 SADP 优先、ISAPI 兜底的双通道
- 新增 SADP 激活、SADP 重启（未激活设备也能处理）
- 探测包改为 `inquiry` + `inquiry_v32` 双发
- 前端新增“批量激活”，说明区标注双通道行为
- 模拟设备支持 update / activate / reboot 下发，可离线联调

**v0.1.0**
- 首个版本：SADP 组播/跨网段搜索、ISAPI 改 IP/改名/校时/改密码/激活/重启、CSV 台账
