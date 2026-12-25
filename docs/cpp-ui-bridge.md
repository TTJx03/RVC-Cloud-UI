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
  `refresh_devices` / `set_mode` / `select_model` / `use_model` /
  `set_device`（`{"kind":"mic"|"output","label":...}`）/
  `set_wasapi` / `set_param` / `set_params` / `apply_preset` /
  `connect` / `disconnect` / `start_streaming` / `stop_streaming`。
  选择类命令写回同一份 `config.json`；长操作（连接、上传并切换
  模型、开始变声）在工作线程执行，命令立即返回带 `busy` 的
  `state`，进度与结果通过推送的 `state` 事件到达
  （`status_text` / `busy` / `streaming` / `stats`）。
  已连接时选模型会立即上传（如需）并切换；未连接时先记录，
  开始变声时自动应用。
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

## 当前实现

- Python 业务层：`src/client/service.py` —— 原
  `client_qt.adapter` 的 Backend/AudioEngine 抽成无 Qt 依赖的
  服务（Qt 信号换成同名 `Event`）；`client_qt.adapter` 变为
  薄封装，把事件转回 Qt 信号、回调切回 UI 线程，Qt 版行为不变。
- Python 桥接：`src/client/ui_bridge.py`
  - `CoreBridgeHandler` 托管一个 `service.Backend`，命令直接
    驱动真实设备/模型/音频；状态事件广播给所有 UI 连接。
  - `UiBridgeServer`：回环绑定强制校验、多连接、事件广播。
  - 模型目录建在 PanelUI.exe 旁边（`hello` 携带 `exe_dir`），
    不往 C 盘用户目录塞；旧默认路径自动迁移，自定义路径保留。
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

3. 逐步迁移界面：变声页已有模式切换、设备选择、模型列表、
   开始/停止与状态/延迟显示，桥接已托管抽取后的
   Backend/AudioEngine。接下来是参数页（用 `param_defs` 动态
   生成）、云端页（SSH/隧道/一键部署）、本地服务启停、ESP32。
4. 完整对接：云端部署、隧道、咬字录制、延迟统计推送
   （`state` 事件 + `broadcast` 已预留）、ESP32 桥接。
5. 打包：单入口启动器拉起 Python 核心 + PanelUI，生成随机端口与
   token 经环境变量传递；任一进程退出时收尾另一个。
6. 资源占用：窗口不活跃时降帧 / 特效开关（PanelUI 原设计为持续
   渲染 + 模糊 + 粒子）。
