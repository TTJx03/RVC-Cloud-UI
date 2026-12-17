# RVCLink UI 框架迁移：Tkinter/CustomTkinter → PySide6

状态：PySide6 UI 已作为**独立新 UI 层**落地，旧 Tkinter 客户端完整保留、
入口未动。两个 UI 共用同一套核心模块与同一份配置文件格式。

## 核心代码保护清单（未修改）

以下文件在迁移中**零修改**（以迁移前 SHA-256 校验，见文末）：

| 文件 | 职责 |
|---|---|
| `src/client/cloud.py` | SSH 连接/隧道、一键部署、环境包、预设、令牌读取、咬字干声上传、AutoDL 余额 |
| `src/client/protocol_client.py` | RVCClient 线协议（HELLO/CONFIG/模型/音频/上传/PING） |
| `src/client/config.py` | PARAM_DEFS、预设、clamp、build_server_config、配置读写（密钥不落盘） |
| `src/client/ssh_parse.py` | 登录指令解析 |
| `src/common/protocol.py` | 协议帧编解码 |
| `src/server/*` | 云端服务、RVC 引擎适配、deploy.sh |
| `src/client/app.py` | 旧 Tkinter UI **及其中的非 UI 音频逻辑**（见下） |
| `src/run_client.py` | 旧入口 |
| `requirements-client.txt`、`packaging/RVCLink.spec` | 旧构建 |

### app.py 中被复用的非 UI 逻辑（import 复用，不复制）

`client.app` 同时包含旧 UI 与实时音频逻辑。Qt 适配器只 import 其
纯逻辑部分，不实例化任何 Tk 窗口：

- 设备：`list_audio_devices`、`sort_devices`、`hostapi_rank`
- 重采样/电平：`resample_int16`、`audio_out_rate`、`pcm16_peak_dbfs`、
  `write_wav_pcm16`
- 缓冲/欠载：`PlaybackGate`、`AdaptiveJitterBuffer`、
  `UnderrunWatchdog`、`RollingCounter`、`trim_playback_buffer`、
  `put_drop_oldest`、`decay_tail_pcm`、`fade_in_pcm`
- 录制：`streaming_input_blocksize`、`record_stream_candidates`、
  `open_record_stream`、`ARTICULATION_*` 常量
- Windows 调度：`raise_process_priority`、`set_mmcss_pro_audio`
- 常量：`SAMPLE_RATE`、`WIRE_IN_RATE`、`OUTPUT_BLOCKSIZE`、
  `SEND_QUEUE_MAX_BLOCKS`、`APP_VERSION`、`EXTENSIONS`

若运行环境没有 tkinter/customtkinter（Qt-only 安装），适配器先注入
最小 stub 再 import，纯逻辑仍可加载；旧 UI 本身不会被创建。
`requirements-qt.txt` 因此不含 customtkinter。

### 唯一“胶水”代码及其边界

`src/client_qt/adapter.py` 中的 `AudioEngine` 是流式接线胶水：
sounddevice 输入/输出流 ↔ 发送队列 ↔ `RVCClient.send_audio` /
`on_audio_out`，以及看门狗恢复动作（adapt/soft/hard）。
其行为逐项对齐旧 `RVCLinkApp._start_audio/_input_callback/
_audio_send_loop/_on_audio_out/_output_callback/_watchdog_tick/
_recover_audio`：同样的 blocksize、WASAPI 独占仅对 WASAPI 设备、
16 kHz 上行、本地音量、抖动缓冲裁剪、欠载衰减/淡入、计数与
恢复分级。所有算法决策都调用上表中的原有类/函数，未改采样率、
缓冲区参数或恢复阈值。

## 新旧代码结构对照

```
src/
  run_client.py            旧入口（未动）
  run_client_qt.py         新入口（独立）
  client/                  核心 + 旧 UI（未动）
    app.py  cloud.py  config.py  protocol_client.py  ssh_parse.py
  client_qt/               新 UI 层（本次新增）
    __init__.py
    adapter.py             Backend 状态/核心调用 + AudioEngine + Worker(QThread)
    theme.py               设计 Token + QSS（深色/浅色/跟随系统）
    window.py              主窗口：导航/标题栏/变声/参数/云端三页
    main.py                入口逻辑 + --smoke-test
  common/  server/         未动
requirements-client.txt    旧依赖（未动）
requirements-qt.txt        新依赖（PySide6 等）
packaging/RVCLink.spec     旧打包（未动）
packaging/RVCLinkQt.spec   新打包
```

## 线程模型

- 阻塞核心调用（SSH、部署、模型上传/切换、隧道、令牌、余额等）
  全部在 `adapter.Worker`（QThread）中执行，结果经 Signal 回 UI 线程。
- 协议接收线程的回调（音频/统计/模型/断开）只发 Qt Signal 或写
  音频缓冲，不直接碰控件。
- PortAudio 输入回调只拷贝+入队（`put_drop_oldest`），重采样在
  发送线程；输出回调只读抖动缓冲。页面切换不重启音频引擎；
  参数调整走 400 ms 防抖后下发 CONFIG，不重建音频链路。
- 主机密钥确认：SSH 线程发 Signal 弹窗并等待用户确认（180 s 超时，
  与旧版一致）。
- 关窗：保存配置（不含密钥）、停音频、断开客户端与隧道。

## 功能接线清单（全部真实调用核心，无模拟数据）

- 变声：服务器地址/端口/令牌（显隐）、测试连接、一键建立/断开隧道、
  设备列表、保存/载入配置、隧道状态；模型卡片（本地+云端、选中/
  双击使用、使用中徽标）、导入/上传（进度）/使用（本地先上传确认）/
  删除（二次确认）/打开目录/刷新云端；麦克风/输出设备下拉、WASAPI
  独占开关、刷新设备；咬字开关（持久化+下发 CONFIG）、录制干声
  （5 秒进度/取消/太安静确认/自动上传）；实时延迟五卡（异常变色）；
  开始/停止变声（含自动隧道、直通假变声警告）。
- 参数：7 个预设（含自动调优按 RTT）、基础/RVC参数/流式高级三页签、
  全部 PARAM_DEFS 滑块+数值同步（范围/步进/单位/说明原样）、
  音高算法下拉；修改防抖保存+下发。
- 云端：AutoDL/优云智算/自定义配置预设（切换不清空已填 SSH）、
  SSH 地址/端口/用户名/密码/私钥/登录指令识别/远程工作目录/
  测试连接并探测目录；显卡类型分段+检测显卡；部署进度面板
  （步骤/已用时/不确定进度条/滚动日志/成败保留、部署中锁定预设与
  部署按钮）；测试连接/一键部署/启动/停止/重启/刷新状态/环境修复/
  下载日志/建立隧道/删除部署；AutoDL Token/余额接口/查询余额；
  注意事项、云端日志（等宽、自动滚动）。

## 运行与构建

```bat
py -m pip install -r requirements-qt.txt
py src\run_client_qt.py
py src\run_client_qt.py --smoke-test
py -m PyInstaller --noconfirm --clean packaging\RVCLinkQt.spec
```

旧版仍可：`py src\run_client.py` / `packaging\RVCLink.spec`。

## 已知事项

- 主题选择不持久化（与旧版一致，每次启动默认深色）。
- Qt 版 EXE 尚未在 Windows 实机验证（本机为 Linux，offscreen 截图
  与 smoke 已过）；首次 Windows 构建需确认 PySide6 插件收集与
  sounddevice/paramiko 打包。
- 分支：本次在工作区直接新增文件，未建 Git 分支、未推送（按任务
  要求不推送）；合入时建议建 `ui-pyside6-migration` 分支整体提交
  新增文件，核心文件无 diff 可直接核对。

## 设计参考与归属（2026-12-17 视觉打磨）

本轮 Qt 视觉打磨（炭黑深色 / 暖纸浅色、细滑杆、状态胶囊、克制的
粉色强调）参考了开源项目 RVC Studio（GitHub: Mavic-png/rvc-ui-，
MIT License，Copyright 含 Mavic-png 等）的界面方向。该项目的
NOTICE 说明其配色与设计 token 参考「歸藏設計」(AGPL-3.0) 的公开
设计规范、未使用其源代码。

本项目为**独立实现**：未复制该参考项目的任何源代码、QSS、素材或
文案；`src/client_qt/theme.py` 的 token 与样式、`window.py` 的
电平表与页面淡入均为本项目原创代码，仅借鉴「专业音频工作站」
这一通用设计方向（深炭黑 / 暖纸配色、细轨道滑杆、胶囊状态）。
核心代码（cloud / protocol / config / server / adapter 逻辑）
在本轮中未修改。

## 布局密度重做（2026-12-17，对照参考截图）

对照 RVC Studio 参考截图的布局密度与结构（独立实现，未复制代码/
QSS/素材，归属见上节）重排 Qt 界面为紧凑专业音频工作台：

- 左侧栏：品牌、「开始变声」主按钮置顶、导航（主控台/参数/
  云端部署）、模型/云端/麦克风状态、底部主题切换。
- 主控台：顶部控制台卡（当前模型、隧道状态、IN 电平、延迟五项
  内联），其下连接、模型、设备与咬字紧凑卡片；大段说明改为
  小字或 tooltip。
- 参数页：预设单行；滑杆 3 列网格（标签左、数值右、细轨道在下），
  参数说明移入 tooltip，数值仍可直接编辑。
- 云端页：紧凑表单（SSH/密码/私钥/登录指令/工作目录同排），
  显卡与部署合并，日志高度收紧，注意事项默认折叠。
- 粉色仅用于主按钮（开始变声/测试连接/使用/录制干声/一键部署）
  与焦点强调。

仅改 `src/client_qt/theme.py`、`src/client_qt/window.py` 与本文件；
核心文件哈希核对零修改。226 测试 + Qt smoke 通过，截图
`/tmp/qt3-{voice,params,cloud}{,-light}.png`（Linux offscreen，
Windows 实机字体/滑杆手柄形状可能略有差异）。未推送。

## 侧栏细节（2026-12-17）

- 删除主题切换（深色/浅色/系统），固定炭黑深色；`apply_theme` /
  `tokens_for` 保留参数兼容 `main.py`，内部忽略。
- 导航三项（主控台/参数/云端部署）加 QPainter 绘制的线条图标
  （推子/滑杆/云朵，无素材文件、无 emoji），选中粉色、常态灰色。
- 导航状态区分：常态透明灰字；悬停灰底 + 灰色左强调条；
  选中深灰底 + 粉色左强调条 + 粗体白字。
- 左侧状态区完整显示模型/云端/SSH 隧道/变声/麦克风/音频输出，
  标题小字 + 值换行，不再省略截断。
- 品牌区预留 32×32 图标位（现粉色圆点），用户 .ico 到位后替换
  窗口/程序图标与此处。
