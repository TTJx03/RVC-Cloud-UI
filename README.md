# RVCLink 云端实时变声（干净室重构版）

依据书面规格从零实现的客户端 + 服务端源码：Tkinter 三页界面
（变声 / 参数 / 云端）、长度前缀帧协议、令牌认证、模型分块上传
（SHA-256 校验）、SSH 一键部署（在服务器上拉取魔塔 RVC 包）与隧道、
实时延迟面板，并附 Windows EXE 打包配置。

> **重要边界**
> - 这是干净室重构，未解密/未运行原版加密载荷，协议帧格式为本版
>   自有设计（见 `analysis/protocol.md`），客户端与服务端需成对使用。
> - 一键部署会按显卡类型在**服务器上**下载魔塔 RVC 包并解压，服务端
>   尝试加载包内推理管线；加载失败自动回退 NumPy 直通处理，并在
>   READY/统计中给出具体原因。**真实推理已于 2026-12-14 在 AutoDL
>   RTX 4090D 上实测跑通**（普通 Nvidia 魔塔包 + 自带 guanguanV1
>   模型，见下文「接入真实 RVC」）；50 系包尚未实测。
> - Windows EXE 必须在 Windows 上构建（PyInstaller 不能从 Linux
>   交叉编译），本包提供本地构建脚本与 GitHub Actions 工作流。
> - 咬字算法已接入：变声页本地录制干声上传云端，开关控制云端生效
>   （见「咬字算法」）。

## 目录结构

```
output/
├── src/
│   ├── run_client.py              # 客户端入口 (源码/frozen 通用)
│   ├── client/app.py              # 主界面（变声/参数/云端）
│   ├── client/protocol_client.py  # 协议客户端
│   ├── client/config.py           # 参数定义/预设/配置持久化
│   ├── client/cloud.py            # SSH 部署/魔塔包拉取/隧道 (paramiko)
│   ├── client/ssh_parse.py        # 登录指令解析
│   ├── server/rvc_server.py       # 云端 TCP 服务
│   ├── server/engine.py           # 可插拔引擎（默认直通）
│   ├── server/rvc_engine_adapter.py # 魔塔 RVC 包引擎适配 (懒加载+回退)
│   ├── server/deploy.sh           # 服务端安装/启停脚本
│   └── common/protocol.py         # 共享协议（类型常量+帧格式）
├── packaging/RVCLink.spec         # PyInstaller 打包配置 (windowed)
├── packaging/build_exe.py         # Windows 构建脚本
├── build_windows.bat              # Windows 双击构建
├── .github/workflows/build-windows-exe.yml  # CI 构建 EXE
├── analysis/protocol.md           # 协议分析与设计说明
├── analysis/ui_structure.md       # 界面结构说明
├── tests/                         # unittest 测试
├── requirements.txt
└── requirements-client.txt        # 客户端 + 打包依赖
```

## 运行客户端（Windows 为主）

需要 Python 3.10+（含 tkinter，官方安装包默认带）。

```bat
cd output
py -m pip install -r requirements.txt
cd src
py -m client.app
```

- `sounddevice` 负责麦克风/输出与设备枚举；`paramiko` 负责云端页
  SSH 部署/隧道；`soxr` 可选（高质量重采样，缺失时用 numpy 插值）。
  缺哪个依赖，界面会明确提示装哪个，其余功能照常可用。
- 设备选择（2026-12-16 实机结论）：同一设备优先选
  (Windows WASAPI) 版本且**不开独占**，切屏最稳；MME 版可作
  备选；WASAPI 独占在全屏游戏切屏时可能断音、还会抢占麦克风
  让 QQ 等软件拿不到设备；DirectSound 版丢块/欠载明显更多。
  WASAPI 独占开关仅对 WASAPI 版设备生效。开始变声时客户端会把
  自身进程优先级提到高于正常，减少切屏/后台时的断音。
- 无头自检：`python -m client.app --smoke-test`
  （Linux 下用 `xvfb-run -a python -m client.app --smoke-test`），
  会构建界面、切换三页与参数子页后以退出码 0 结束。

## 打包 Windows EXE

PyInstaller **不能从 Linux/macOS 交叉编译 Windows exe**，必须在
Windows 上构建（本地或 GitHub Actions 的 `windows-latest`）。

### 方式一：本地 Windows 构建

需要 Python 3.12（或 3.10+，python.org 官方安装包含 tkinter）。

```bat
cd output
build_windows.bat
```

或手动执行：

```bat
py -m pip install -r requirements-client.txt
py packaging\build_exe.py
```

产物：`dist\RVCLink\RVCLink.exe`（无控制台窗口，双击运行；整个
`dist\RVCLink` 目录需保持完整）与分发包 `dist\RVCLink-win64.zip`。
把图标放到 `packaging\icon.ico` 后重新构建即可替换默认图标。
一键部署所需的 `server/`+`common/` 已作为数据文件打进 exe 目录，
冻结版客户端可直接上传部署，不依赖源码目录。

### 方式二：GitHub Actions 构建

把本目录（`output/` 内容）作为仓库根目录推到 GitHub，在 Actions
页手动运行 **Build Windows EXE** 工作流（或推送 `v*` 标签）。
工作流在 `windows-latest` + Python 3.12 上装依赖、跑单元测试、
构建 exe、运行 `RVCLink.exe --smoke-test` 自检，最后把
`RVCLink-win64.zip` 作为 artifact 上传，下载解压即可运行。

## 部署服务端

### 方式一：客户端一键部署（推荐）

推荐云端环境：PyTorch 2.1.2 镜像、Python 3.10、
Ubuntu 22.04、CUDA 11.8。如果所选平台没有预装上述环境，开机后执行
`pip install torch==2.1.2+cu118 torchvision torchaudio --index-url https://download.pytorch.org/whl/cu118`
（注：部分网络下 download.pytorch.org 可能很慢或超时，优先选预装镜像）。
2080Ti 等老卡可能因驱动不支持高版本 CUDA 导致无法开机，优先选 3090 / 4090。

云端页顶部有**服务商预设**栏，顺序固定为 AutoDL / 优云智算 / 自定义配置。
预设只预填 SSH 格式提示、推荐镜像提示和默认值，核心部署逻辑通用，
SSH 地址、SSH 端口、用户名、密码、远程工作目录选完预设后都可再
手动修改。RVC 包与环境包链接是客户端内部默认值（按显卡类型自动
选择），不在界面显示：

- 「AutoDL」：预填 AutoDL SSH 格式说明与镜像提示，远程工作目录默认
  `/root/autodl-tmp/rvc-cloud`；仍需粘贴自己的 SSH 登录指令和密码。
- 「优云智算」：预填优云智算 SSH 格式说明与镜像提示，远程工作目录默认
  `/root/rvc-cloud`（请按实例实际可写/数据盘核对）；仍需粘贴自己的
  SSH 登录指令和密码。
- 「自定义配置」：字段完全手动填写。切换任意预设都**不会清空**已填的
  SSH 地址/端口/用户名/密码/登录指令/私钥路径，只更新提示与默认值；
  远程工作目录仅在仍是上一预设默认值时跟随新默认，手动改过的目录会被保留。
  旧版配置里保存的 EA .zip 默认链接会自动迁移到当前 .7z 默认链接；
  配置里真正自定义的链接仍会被内部沿用。填好 SSH 地址、端口、
  用户名、密码后可点「测试连接并探测目录」，按
  `/root/autodl-tmp`、`/root`、`/home/<当前用户>`、`/workspace`、`/data`
  的优先级探测第一个可写目录，自动填入远程工作目录（追加 `/rvc-cloud`）；
  探测失败会提示手动填写。

不同服务商的 SSH 地址格式、默认工作目录可能不同，选预设后仍需核对并
粘贴自己的实际信息；从魔塔拉取包的逻辑通用，不依赖特定服务商。

1. 在云厂商开一台机器，复制其 SSH 登录指令。
2. 打开客户端「云端」页，选服务商预设，粘贴指令点「识别登录指令」，
   填密码或私钥路径，核对远程工作目录。
3. 选择**显卡类型**（会保存到配置，下次自动恢复），客户端内部按
   显卡类型选择魔塔包（链接不在界面显示）：
   - 「普通 Nvidia」：30/40 系（含 4090D），下载
     `RVC20260718NvidiaEA.7z`
   - 「50 系」：5060/5070/5080/5090，下载
     `RVC20260718Nvidia50x0EA.7z`
   两个包都是魔塔（ModelScope）直链，默认地址常量在
   `src/client/cloud.py`。
   也可点「检测显卡」：通过 SSH 运行 `nvidia-smi` 自动选中推荐类型，
   仍可手动改选；部署时手动选择永远优先，检测只做推荐并记录日志。
   环境包是预置好的 .venv 压缩包（.tar.gz），同样为内部默认值：
   普通 Nvidia 用魔塔 `rvc-env-py310-cu118.tar.gz`（约 234MB，
   对应 Python 3.10 / CUDA 11.8 镜像），50 系环境包暂未就绪、
   走 pip 装依赖。
4. 点「一键部署并启动云端」，流程为：
   - 上传 `server/`+`common/` 到远程工作目录
   - **在服务器上**按显卡类型拉取 RVC 包到 `packages/`（镜像里有
     aria2c 时用 8 连接多线程下载，不额外 apt 安装；否则 curl
     断点续传、无 curl 时 wget -c。aria2 分段下载中断时进度保留，
     再点一键部署续传；已解压过则跳过，重复部署很快）
   - 解压到 `rvc-package/`（.zip 优先 unzip 快速解压，解压前先用
     python3 zipfile 校验 zip-slip/符号链接成员，无 unzip 时用
     python3 zipfile 解压；.7z 优先系统 7z/7zz，其次 py7zr，
     最后 apt 装 p7zip-full），自动识别真正的 RVC 根目录：
     特征为同时存在 `infer` 与 `configs` 目录，或存在 `infer/modules`；
     EA 包解压后直接是根目录、旧包多层嵌套都能识别（取最内层匹配），
     不写死路径、不依赖压缩包文件名。识别结果用于服务启动
     （`RVC_PACKAGE_ROOT`）、模型目录与上传路径，并打印到日志
   - 安装依赖：若已有 venv 且 import 验证通过，直接跳过（缓存
     环境）；否则有环境包时先在服务器上下载环境包
     （aria2c/curl 同 RVC 包），经路径穿越/符号链接守卫校验后
     解压为 `.venv` 并 import 验证，通过则跳过 pip（日志打印
     「环境包阶段」用时）；环境包下载/解压/验证失败会大声记日志
     并自动回退下面的 pip 路径，不会假装成功。pip 路径：服务端
     venv（`--system-site-packages`，保留镜像的
     PyTorch 可见）+ numpy；RVC 依赖在已验证的 AutoDL 镜像
     （Python 3.10 / torch 2.1.2+cu118）上装固定最小集
     （faiss-cpu、librosa、transformers、praat-parselmouth、
     torchaudio 等），其它镜像装过滤后的包内 requirements
     （过滤 Windows 专用包/平台标记/本地路径与 torch 三件套，
     过滤项逐条记日志），核心模块缺失时一套失败自动试另一套；
     若核心模块齐全、仅缺 fcpe 链（torchfcpe 等），只补装 fcpe
     小链并重试，绝不回退整套依赖重下。「环境修复」会先删 venv，再按环境包/pip 同样流程重装。pip 带 --timeout/--retries 且
     保留 wheel 缓存。装完会在 venv
     里逐个 import 验证必需模块；仍有缺失时部署会明确报
     「依赖未就绪、只能直通假变声」，不会假装成功——此时点
     云端页「环境修复」重装依赖（修复也会做同样的导入验证）。
     选模型/测试连接/开始变声时若引擎是直通模式，客户端会
     弹窗警告并给出原因
   - 把 RVC 根目录写入远程工作目录的 `rvc_env.sh`
     （`RVC_PACKAGE_ROOT`，无秘密），后续启动/重启/修复自动生效
   - 在服务器上生成令牌（`token.txt`，权限 600，不进日志）、
     启动服务，**令牌与端口自动填回「变声」页**
   部署期间云端页「部署与服务」区有醒目的**一键部署进度面板**：
   显示当前步骤、已用时间、进度条和滚动部署日志，成功/失败的
   最终状态会保留在面板里；部署期间预设单选和部署按钮禁用，
   切换到其它页面再回来进度不丢失，右下角状态栏也会持续显示
   「正在一键部署… 已用时间 | 当前步骤」；下载/解压/环境包/依赖安装
   各阶段结束时日志会打印该阶段用时，方便定位慢在哪一步。
5. 部署成功后客户端会**自动建立 SSH 隧道**（本地
   `127.0.0.1:8765` → 云端 `127.0.0.1:8765`）；回「变声」页
   导入/上传模型、选设备、点「开始变声」即可。隧道建立失败时
   会明确提示部署已成功、隧道失败的原因，可点变声页
   「一键建立隧道」重试。

服务默认只监听云端 `127.0.0.1:8765`，靠 SSH 隧道访问，
不要把端口直接暴露公网。注意 AutoDL 的自定义服务端口
（如 6006/6008）是 **HTTP 映射**，不能承载本协议的裸 TCP，
所以连接必须走 SSH 隧道，变声页地址保持 `127.0.0.1:8765`。

隧道是自动的：变声页的测试连接、刷新/上传/使用/删除云端模型、
开始变声，在隧道未建立时都会先自动建立隧道再继续原操作；
令牌为空时还会自动从云端远程工作目录的 `token.txt` 读取令牌填入
（已部署的服务无需重新部署）。云端页主机为空但填了登录指令时，
部署/建隧道等动作前会自动识别主机/端口/用户。连接被拒绝时
（WinError 10061）会提示隧道未建立并提供一键建立重试，
而不是只显示原始错误码。

### 方式二：手动部署

把 `src/server/` 与 `src/common/` 拷到云端某目录的 `src/` 下：

```bash
cd /root/autodl-tmp/rvc-cloud
bash src/server/deploy.sh install   # venv + numpy + 生成 token.txt
bash src/server/deploy.sh start     # nohup 后台启动
bash src/server/deploy.sh status    # 查看状态
bash src/server/deploy.sh logs      # 跟日志
bash src/server/deploy.sh stop      # 停止
```

`deploy.sh` 支持环境变量 `INSTALL_DIR / BIND / PORT / PYTHON`。
也可直接前台运行：

```bash
PYTHONPATH=src python3 -m server.rvc_server \
  --host 127.0.0.1 --port 8765 \
  --token-file token.txt --models-dir models
```

## 配置与秘密

- 配置保存在 `~/.rvclink/config.json`（可用环境变量
  `RVCLINK_CONFIG` 改路径），含服务器地址、设备选择、全部参数、
  云端主机/远程工作目录、显卡类型（`gpu_type`）等；变声页也可手动
  保存/载入到任意 JSON。
- **密码、AutoDL Token、服务令牌、私钥内容只保存在会话内存，
  永不写入配置文件**（保存时强制剔除）。重启客户端后需重新填写
  令牌；令牌在云端远程工作目录的 `token.txt`（权限 600）。
- 私钥只保存**路径**。SSH 主机密钥先查系统/用户 `known_hosts`，
  未知密钥弹窗核对指纹后才信任，密钥变更一律拒绝。

## 模型管理

- 本地模型目录默认 `~/RVCLinkModels`，「导入模型」把
  `.pth`/`.index` 复制进来；列表合并显示本地与云端模型
  （名称/来源/大小/状态）。
- 「上传到云端」：256 KiB 分块、进度显示、SHA-256 校验，
  `.pth` 与同名 `.index` 一起上传；云端存于远程工作目录 `models/`，
  单文件上限 2 GiB。「使用」切换当前模型，「删除」需确认。

## 咬字算法

变声页「咬字算法」区：本地录制干声 + 「启用咬字算法」开关。
干声在**本地**录（云端麦克风延迟会吃掉录制时长、效果差），
录完自动经 SSH 上传到云端 RVC 根目录
`rvc_articulation/articulation_pad.wav`（根目录按部署记录
`.rvc_package.json` 自动识别，旧部署自动扫描定位）。

使用步骤：

1. 确保已连接云端并建立隧道（云端页填好 SSH 信息）。
2. 点「录制干声」，对着本地麦克风连续说话约 5 秒
   （清唱或朗读均可）；太安静会提示重录。录完自动上传，
   成功有弹窗提示。
3. 勾选「启用咬字算法」（开关会保存，下次启动恢复；
   需额外推理时长 > 0，本地同款预设的 1.4 秒即可）。
4. 选择模型，点击「开始变声」。

服务端按包内 `rvc_articulation/core.py` 的语义在 16 kHz
应用干声：填满额外推理上下文（峰值归一化 0.35），首帧整段
上下文为干声，之后每帧常驻钉住上下文前一半。干声缺失或
额外推理时长为 0 时不生效，统计里
`articulation_enabled/articulation_active` 如实报告并在
服务端日志大声提示，不会假装咬字已工作。

## 参数与预设

参数页三个子页（基础 / RVC参数 / 流式高级）覆盖规格全部参数：
响应阈值、音调、性别因子、检索特征占比、响度因子、采样长度、
淡入淡出、额外推理时长、音高算法（pm/rmvpe/fcpe）、本地输出音量、
filter_radius、protect、sid、extra_frame、crossfade、SOLA 搜索窗。
预设（极低延迟/低延迟/平衡/本地同款/抗抖动/音质优先/自动调优）
只调整采样与流式参数；自动调优按实测往返延迟选档。修改自动保存，
已连接时防抖下发 CONFIG。

实时变声推荐直接点预设：「本地同款」（采样 0.26 秒、额外推理
1.4 秒，与本地 realtime_gui 同参数，清晰度最好，端到端约
0.6~1 秒）或「低延迟」（采样 0.1 秒、额外推理 0.8 秒）。
额外推理时长是历史上下文，决定咬字清晰度但几乎不加延迟
（2080 Ti 实测 0.25->1.4 秒推理仅 18->21 ms），所以各预设都
给了充足上下文，区别主要在采样长度带来的块延迟。男声转女声
模型音调约 +12 半音，响度因子 1.0。
服务端对每块做 SOLA 交叉淡化（crossfade 默认 0.05 秒、SOLA
搜索窗默认 20 ms）消除块边界咔哒声；客户端播放缓冲目标约
300 ms（自适应上调到 500 ms，修剪上限随块长留突发余量），
超过上限丢弃最旧音频，避免延迟越积越大。

欠载看门狗自动恢复：切屏/系统调度导致丢块/欠载暴涨，或网络
往返抖动超过 300 ms（游戏时隧道往返曾从 37 ms 尖峰到
650/1057 ms 抽空缓冲，云端推理仍约 21 ms）时，若播放缓冲里
还有音频，只自动增大播放缓冲目标并复位计数，不清缓冲、
不中断声音（清掉健康缓冲本身就是断音）；缓冲抽空或云端音频
停滞时才软同步（清播放/发送缓冲、重新预填充、计数复位），
短时间内再次抽空/停滞则硬重启本地音频流。连接与模型不中断，
恢复有 10 秒冷却防频繁触发，状态栏会提示自动恢复。客户端放
后台最小化时同样生效。延迟面板的丢块/欠载同时显示累计值和
近 1 分钟数值，稳定后近 1 分钟应回到 0/0。

响应阈值是噪声门（默认 -40 dB）：输入低于阈值时服务端把输出
平滑淡出到静音（带约 250 ms 保持，不切小声尾音），否则 RVC 会
把静音合成出底噪，关麦也能听见。调法：静音时还有底噪就往
-40 方向调高（-45~-35 之间试）；小声说话被切掉就调低。
**-60 dB 近乎关闭门控**，不要设这么低。旧配置里保存的低阈值
不会被默认值覆盖，需要手动改回 -40 左右。

服务端输出带轻量动态去齿音（de-esser）：齿音（滋/切）时
RVC 输出的 6 kHz 以上高频偶尔过冲，听感是短促电流滋声；
去齿音只在高频包络相对全频异常升高时把高频成分平滑压低
最多约 6 dB，正常语音不触发，不会把声音压闷。

## 接入真实 RVC（引擎扩展）

### 魔塔包自动适配（默认）

一键部署下载魔塔包后，`deploy.sh` 启动服务时会带上
`RVC_PACKAGE_ROOT=<定位到的 RVC 根目录>`（来自远程工作目录的
`rvc_env.sh`）。服务端 `src/server/rvc_engine_adapter.py` 会在
首次选择模型/收到音频时懒加载包内管线：先校验根目录标记，再依次
尝试已知的流式入口（`infer.lib.rtrvc.RVC`、
`tools.rvc_for_realtime.RVC` 等），并尝试用包的模型加载方法加载
所选 `.pth`/`.index`。

- 只有流式入口可调用**且**模型被接受时，引擎状态才报
  `mode="rvc"`；否则回退直通处理，READY/STATS/MODEL_STATE 的
  `engine_status` 会给出精确原因（目录不存在、管线导入失败、
  只有文件级管线、模型加载失败、推理异常等），不会假装已变声。
- **真实推理已实测**（2026-12-14，AutoDL RTX 4090D，PyTorch
  2.1.2+cu118 / Python 3.10）：普通包解压为 `RVC20260718Nvidia/`，
  入口 `infer.rtrvc.RVC`，自带 guanguanV1/keruanV1/kikiV1 模型与
  index 已链接到 `models/`；合成音频经隧道验证输出非静音且与输入
  不同，预热后每 0.25 秒块推理约 96 ms。首次选模型含 HuBERT/RMVPE
  加载与 CUDA Graph 预热，约需 20–30 秒。50 系包未实测。
- 手动指定：`RVC_PACKAGE_ROOT=/path/to/RVC bash src/server/deploy.sh restart`
  或服务端参数 `--rvc-package-root /path/to/RVC`。

### 自定义引擎适配器

也可以在云端你的 RVC 环境（PyTorch + RVC 管线 + HuBERT/RMVPE
权重）里写一个适配器类，优先级高于魔塔包自动适配：

```python
class RVCEngine:
    name = "rvc"
    def set_model(self, model_path, index_path=None):
        ...  # 加载 .pth / .index
    def process_audio(self, pcm: bytes, config: dict, sample_rate: int):
        ...  # int16 单声道 PCM 进 -> int16 单声道 PCM 出
        return pcm_out, {"inference_ms": ...}
```

启动服务时指定（`deploy.sh` 会透传该环境变量）：

```bash
RVC_ENGINE_MODULE=/root/rvc/adapter.py:RVCEngine \
  bash src/server/deploy.sh restart
# 或模块形式: RVC_ENGINE_MODULE=my_rvc_adapter:RVCEngine
```

`config` 含客户端下发的全部参数（音调、检索特征占比、f0 算法、
filter_radius、protect、sid、流式参数及 `extensions` 扩展字典），
适配器可直接映射到自己的推理管线。适配器加载失败时服务会明确
报错退出，而不是悄悄直通。

## AutoDL 余额

云端页保留 Token 与余额查询界面。本版**不内置臆造的 AutoDL API**：
未填「余额接口」时查询会明确提示去控制台看；若你有可用接口
（接受 `Authorization: Bearer <token>` 并返回 JSON），填入后即可
查询。Token 仅存会话内存。

## 测试

```bash
cd output
python -m unittest discover -s tests -v
cd src && xvfb-run -a python -m client.app --smoke-test   # Linux 无头
```

覆盖：协议编解码/截断/超限、SSH 指令解析、预设与配置秘密剔除、
服务商预设（AutoDL/优云智算/自定义配置）默认值与切换保留已填
SSH 信息/手动目录/手动链接、目录探测
解析、显卡型号推荐（4090D→普通、5090/5070→50 系）与魔塔包地址
选择/自定义链接、RVC 根目录定位（EA 直接根目录 + 旧包嵌套）、
.zip/.7z 解压命令选择、部署命令构造安全（引用、远程工作目录
守卫、删除守卫）、requirements 过滤、显卡类型配置持久化、
引擎适配器回退状态，以及真实 localhost 服务端集成（认证成功/
失败、CONFIG、PING、模型上传+SHA-256、SET_MODEL、音频直通、
MODEL_DELETE）。测试不联网、不连 SSH、不下载魔塔包。

## 已知限制

- 真实 RVC 推理已在 4090D + 普通魔塔包上实测跑通（见上）；
  50 系包与 Windows 客户端实机麦克风流尚未实测。适配失败时仍为
  明确状态报告 + 直通回退，不会假装已变声。
- Windows EXE 需在 Windows 或 GitHub Actions 上构建，Linux
  无法交叉编译（已提供 spec/脚本/工作流，未伪造 exe）。
- 协议与原版私有协议不互通（原版载荷加密，未解密）。
- 咬字干声缺失/额外推理时长为 0 时服务端明确报告未生效
  （`articulation_active=false` + 原因），不会假装已启用。
- 令牌/密码不持久化，每次启动需重新填写（安全取舍）。
- AutoDL 余额无内置接口（不臆造 API）。
- 删除部署只删远程工作目录本身（本地校验 + 云端解析路径复核），
  其中的 RVC 包与云端模型会一并删除。

SSH 隧道低延迟调优：本地转发 socket 与 SSH 传输 socket 都设
TCP_NODELAY（小音频帧不等 Nagle 批量发送），转发 channel 的
SSH 流控窗口放大到 4 MB，传输层 15 秒 keepalive 防静默停滞。

传输采样率降载：麦克风音频以 **16 kHz** 上行（HuBERT 本来就吃
16 kHz，服务端不再需要 48->16 kHz 重采样），转换后音频以
**24 kHz** 下行（客户端 CONFIG 带 `output_sample_rate=24000`，
AUDIO_OUT 的 `sample_rate` 字段标明实际速率，客户端本地重采样到
输出设备速率）。隧道流量从 96+96 KB/s 降到 32+48 KB/s，缓解
paramiko 加密/GIL 在游戏/浏览器抢 CPU 时的往返尖峰（实测曾
650~2236 ms 抽空缓冲，云端推理仍约 21 ms）。代价：24 kHz 的
奈奎斯特频率 12 kHz，女声 12 kHz 以上极高频会被截掉，语音
清晰度基本不受影响。旧客户端不带 `output_sample_rate` 时服务端
按原行为以输入速率返回，向后兼容；采样长度等参数的秒数语义不变。

## 界面与启动动画

深色卡片式 UI（#0f0f1a 背景 / #1e1e2f 卡片 / 粉色强调），三页内容可滚动，底部状态栏固定高度不挤压主界面，延迟数值异常变色（RTT>150ms 琥珀、>300ms 红，近1分钟丢块/欠载>0 琥珀）。

每次启动全屏播放启动动画（源视频 `RVC_Cloud_startup_1080p_30fps.mp4` 预抽帧 10fps 共65帧 + 海报图，因推送工具拒收二进制文件，帧与海报已 zip 后 base64 内嵌在 `src/client/startup_assets.py` 的 `DATA` 中，运行时解压到临时目录播放；本地存在 `assets/` 目录时优先用它。Pillow 播放，失败自动跳过，`--smoke-test` 不播放）。测试：直接启动客户端看动画后进主界面，切换三页、缩放窗口、触发长状态文字确认布局不挤压。
