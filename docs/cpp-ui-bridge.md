# C++ UI ↔ Python 核心桥接协议

架构方向（2026-12-25 确认）：**Python 核心 + C++ ImGui UI，进程间通信**。
Python 继续拥有推理、音频、设备、云端部署等全部核心逻辑；PanelUI
（`cpp-ui/PanelUI`，ImGui + DirectX 11）只负责渲染与发送命令。
核心逻辑不因换界面而改动。

## 选型

| 方案 | 结论 |
|---|---|
| UDP | 不选。模型/设备列表不能被截断或乱序，命令还需要可靠送达 |
| Windows 命名管道 | 不选。Python 标准库没有命名管道服务端，要引入 pywin32 |
| **回环 TCP + NDJSON** | **采用**。Python `socket` 标准库即可，C++ 用 Winsock；可靠、有序、支持服务端主动推送状态；只绑定 `127.0.0.1`，不对外暴露 |

## 协议（v1）

一行一个 JSON 对象（UTF-8，`\n` 结尾），单条上限 1 MiB。

```
请求   {"id": 1, "method": "ping", "params": {}}
响应   {"id": 1, "ok": true, "result": {...}}
错误   {"id": 1, "ok": false, "error": {"code": "unknown_method", "message": "..."}}
事件   {"event": "state", "data": {...}}        ← 服务端推送，无 id
```

- 连接后第一条命令必须是 `hello`，携带 `protocol`（当前为 1）、
  `client`，以及启动时配置了 token 时的 `token`。
- `hello` 成功后服务端立即推送一条 `state` 事件，UI 可直接渲染。
- 当前命令：`hello` / `ping` / `get_state` / `refresh_models` /
  `set_mode`（`{"mode":"cloud"|"local"}`）/
  `select_model`（`{"name":"模型名"}`）。后两者把选择写回同一份
  `config.json` 并返回最新 `state`；模型列表来自本地模型目录
  （`.pth`/`.index` 按文件名分组）。注意：选模型目前只是记录
  选择，真正上传/切换云端模型与开始变声要等 Backend 接入。
- `get_state` 返回：`app_version`、`mode`（cloud/local）、服务器地址、
  麦克风/输出设备名、WASAPI 独占、咬字开关、本地 RVC 根目录、
  ESP32 IP、`params`（已 clamp）、`param_defs`（全部参数定义，
  供 UI 动态生成滑杆）、`connected` / `streaming` /
  `current_model`（桥接托管 Backend 后变为真实值）、`summary`
  （页脚状态摘要）。
- **密钥永不下发**：状态只复制显式白名单字段，配置加载本身也会
  剥离密钥（见 `client/config.py` 的密钥策略）。
- token 通过环境变量 `RVCLINK_UI_BRIDGE_TOKEN` 传递（启动器生成、
  两边进程共享），不写进配置文件。端口可用
  `RVCLINK_UI_BRIDGE_PORT` 覆盖，默认 18765。

## 当前实现（推进顺序第 2 步：最小通信）

- Python：`src/client/ui_bridge.py`
  - `CoreBridgeHandler`：命令面（可注入，之后接 Backend/AudioEngine
    不改协议）；不 import Qt/Tkinter，启动便宜、不建窗口。
  - `UiBridgeServer`：回环绑定强制校验、多连接、事件广播。
- C++：`cpp-ui/PanelUI/src/bridge.{h,cpp}`
  - 后台线程维护连接：`hello` → `get_state` → 每 5 秒 `ping`，
    断开后 1 秒退避重连；UI 线程只读快照，永不被网络阻塞。
  - 页脚右侧显示连接状态点 + Python 给出的 `summary`；
    核心没启动时显示“核心未连接（等待 Python）”，界面照常可用。

## 本地联调

```bat
:: 终端 1：启动 Python 桥接（在仓库根目录）
py -m pip install -r requirements.txt
cd src
py -m client.ui_bridge
:: 看到 UI bridge listening on 127.0.0.1:18765

:: 终端 2 / 直接双击：运行 Actions 下载的 PanelUI.exe
:: 页脚右侧应变为绿点 + “核心已连接 · 云端模式 · rmvpe · auto”
:: （模式/算法以你现有 config.json 为准）
```

先开 PanelUI、后开桥接也可以，UI 会自动重连。关掉桥接进程后
页脚变红点，重新启动后自动恢复。

## 后续步骤（按架构方案推进顺序）

3. 逐步迁移界面：模式切换（cloud/local）与模型选择已落地
   （PanelUI 第一页“变声”）；接下来是设备、参数（用
   `param_defs` 动态生成）、启动/停止。
   启动/停止这一步需要桥接托管真实的 Backend/AudioEngine——目前
   它们在 `src/client_qt/adapter.py` 且依赖 Qt 信号，届时应把
   业务层抽成无 Qt 依赖的服务，Qt 与 PanelUI 共用，核心逻辑仍不改。
4. 完整对接：云端部署、隧道、咬字录制、延迟统计推送
   （`state` 事件 + `broadcast` 已预留）、ESP32 桥接。
5. 打包：单入口启动器拉起 Python 核心 + PanelUI，生成随机端口与
   token 经环境变量传递；任一进程退出时收尾另一个。
6. 资源占用：窗口不活跃时降帧 / 特效开关（PanelUI 原设计为持续
   渲染 + 模糊 + 粒子）。
