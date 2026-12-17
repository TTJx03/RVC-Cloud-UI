# RVC Studio 音频架构深度分析（阶段一）

参考项目：https://github.com/Mavic-png/rvc-ui-（MIT，见其 LICENSE/NOTICE）
核查 commit：`896c483620134855253ac41e64743b1d2381f2a9`（与此前审计同一 commit，
2026-12-17 重新克隆核对，HEAD 未变）。以下行号均为该 commit 的 `rvc_engine.py`。
只读源码分析，未运行/未复制其代码；RVCLink 实现为独立设计。

## 1. 音频回调注册与调用链

- 音频库：`sounddevice`（PortAudio 绑定），`import sounddevice as sd`（:20）。
- 流打开：`_open_audio_stream`（:3217）构造 `sd.Stream(callback=self.audio_callback,
  blocksize=io_frame, samplerate=sr, channels=..., dtype="float32")`（:3225-3234），
  WASAPI 独占时传 `sd.WasapiSettings(exclusive=True)`（:2442-2445），低延迟失败回退默认延迟。
- 启动顺序（`start_stream` :2420）：先建输入/输出 RingBuffer 并预填输出垫片，
  先起推理 worker 线程（:2452），再 `stream.start()`（:2458）开始回调；
  启动失败则停 worker 并关流。停止（`stop_stream` :2490）：abort 流 → join worker
  （3 s）→ 持 `_cb_lock` 清零推理缓冲 → 关流 → 清环形缓冲。
- 回调本体 `audio_callback`（:2534）：PortAudio 按 blocksize 周期调用，
  签名 `(indata, outdata, frames, times, status)`。

## 2. io_frame 计算

- `zc = samplerate // 100`（:2220），即 10 ms 帧长；48 kHz 时 zc=480。
- `io_frame = max(64, int(self.zc))`（:2424），所以 48 kHz 确实是 480 帧/10 ms 回调；
  44.1 kHz 时 441 帧。注释自述目的：压缩 PortAudio/WASAPI 硬件缓冲。
- 输出垫片 cushion = min(max(3*io_frame, 35 ms), block_frame)（:2426），
  约 35–40 ms 抗抖动；启动时输出环预填 `block_frame + cushion` 静音（:2432）。
- 推理块 block_frame 由采样长度换算并对齐到 zc 整数倍（:2221-2231），
  与 10 ms 回调帧是两个尺度：回调小帧进环，worker 按大块取。

## 3. audio_callback 逐项分析（:2534-2631）

1. 数据类型 float32，环内单声道；多声道输入在回调里均值混为单声道
   （>2 声道只取前两声道，:2548-2554），输出复制到双声道、其余声道静音（:2613-2619）。
2. 输入：`_in_ring.write_and_len(x_in)`（:2556）写入输入环，返回丢弃数与可用量；
   可用量 ≥ block_frame 时 `_in_event.set()` 唤醒 worker（:2560-2561）。
   回调不等待 worker，不执行任何推理。
3. 输出：`_out_ring.read_into(y_out)`（:2563）零分配读入预分配缓冲；
   不足时从最后采样 64 采样淡出到零（:2564-2576），恢复时 64 采样淡入（:2577-2582），
   欠载计数只在进入欠载时记一次（`_underrun_active` 边沿触发）。
4. 锁：回调只碰环形缓冲内部锁（切片拷贝，O(frames)）和 `_lat_lock` 计数；
   锁内无推理、无网络/磁盘 I/O。推理在 worker 持 `_cb_lock` 执行（:2670），
   回调不取 `_cb_lock`，所以推理再慢也堵不住回调。
5. 推理跟不上时：输出环读空 → 淡出静音继续回调（设备时钟不停）；
   输入环满 → write 覆盖最旧样本并计 overflow（见 §4）。回调永不阻塞等待。
6. 附带轻量工作：静音淡入淡出增益、RMS 计算、波形 scope 环写入、试听录制拷贝。
   异常全部吞掉并填零输出（:2628-2631），绝不让异常逃出回调。

## 4. _AudioRingBuffer 完整实现（:131-322）

- 结构：预分配一维 float32 NumPy 数组 + 读/写指针 + 长度计数 + 一把 Lock。
  容量在 start_stream 定为 `max(8*block_frame, 4*sr)`（:2430），即至少 4 秒——
  这是防爆的上限，不是目标延迟；正常水位由 worker 修剪控制（§6）。
- 写入 `write_and_len`（:158）：跨尾两段切片拷贝；满时推进读指针丢最旧
  （drop-oldest），单次写入 ≥ 容量时只保留尾部；永不阻塞生产者，返回丢弃数。
- 读取：`read_exact(n)`（:185）不足返回 None（worker 用它等整块）；
  `read_into(buf)`（:200）零分配原地读、不足补零（回调用）；
  `read_all`（:217）供 UI 波形。跨尾均为两段切片，锁内只有拷贝。
- 修剪 `trim_to/_trim_to_locked`（:238-281）：超限时丢最旧到目标长度，
  接缝处把旧头与新头做余弦交叉淡化（默认 64 采样，权重缓存复用），
  向量化在锁内完成。`write_and_trim`（:283）把写入+修剪合成一次加锁。
- 并发模型：单生产者单消费者假设（回调写输入环/worker 读；worker 写输出环/
  回调读），但实现用锁而非无锁，锁粒度是单次切片拷贝。

## 5. 推理 worker 生命周期（_worker_loop :2633）

- 创建/启动：start_stream 中 daemon 线程 `rvc-infer-worker`（:2452），
  Windows 上提线程优先级，绑定 CUDA device（:2635-2650）。
- 等待数据：`read_exact(block_frame)` 不足则 `_in_event.wait(0.02)` 后重试
  （:2660-2665），事件由回调在水位达标时 set；20 ms 超时是兜底轮询。
- 推理：持 `_cb_lock` 调 `_process_block(chunk)`（:2670-2676），
  与模型切换等热操作互斥；同一模型实例只有一个 worker 顺序操作。
- 输出：`out_ring.write_and_trim(y, max_out_backlog, block_frame+cushion, 64)`
  （:2678-2680）单锁写入并修剪积压。
- 异常：`_process_block` 抛错 → `_handle_callback_error()` 并退出循环（:2673-2675），
  即 worker 故障 = 整流停止报错，不是跳过坏块继续（与 RVCLink 阶段一选择不同，
  见设计文档：云端单块异常只丢该块并计数，流继续）。
- 停止：`_running=False` + set 事件 → join 3 s（:2496-2502）；
  剩余环内数据直接 clear，不播完。

## 6. 积压修剪、欠载、时钟漂移

- 输出积压上限 `max_out_backlog = block_frame + max(cushion+4*io_frame, 90 ms)`
  （:2652-2654），超限修剪回 `block_frame + cushion`，64 采样余弦淡化接缝。
  修剪对象是输出环（已推理音频），丢最旧、保最新，发生在 worker 线程。
- 输入侧无主动修剪，只有环满 drop-oldest（容量 ≥4 s，正常永不触发；
  推理长期慢于实时时先表现为输出欠载静音、输入水位上涨）。
- 欠载：回调淡出/淡入 + 边沿计数（§3），无重采样补帧。
- 时钟漂移：源码未发现漂移率估计/重采样修正；唯一机制就是输出修剪
  （注释称"抗双时钟漂移" :2678）+ 输入环 drop-oldest。
  即靠丢弃追赶，不靠变速。标记：**无显式漂移处理实现**。
- 修剪对 SOLA/F0/声码器上下文的影响：修剪发生在推理之后的输出环，
  不回写推理状态，所以不影响 F0/SOLA 上下文，只在播放时间线上跳过一段
  已合成音频并淡化接缝。这是它与"丢输入块"的本质区别（见设计文档过载策略）。

## 7. 本地回调架构 vs RVCLink 云端 TCP 架构

| 维度 | RVC Studio 本地 | RVCLink 云端 |
|---|---|---|
| 生产者 | 声卡回调，设备时钟定周期（10 ms） | TCP 接收，网络突发/粘包/分段，无固定周期 |
| 消费者期限 | 回调硬实时，迟到=爆音 | 客户端抖动缓冲吸收，块级（260 ms）软实时 |
| 缓冲交接 | float32 样本环，样本级丢弃+淡化 | 协议帧队列，块级丢弃，带 seq/时间戳 |
| 输出端 | 本地声卡，读空补静音 | TCP 回传+客户端播放缓冲，发送可阻塞 |
| 状态耦合 | 修剪输出不伤推理状态 | 丢输入块会跳变滚动上下文/SOLA 时间线 |
| 会话 | 单机单流，启停本地控制 | 断线/重连/旧会话清理、单活跃会话 |

共同思想可迁移：生产者永不等待推理、单 worker 顺序操作有状态模型、
有界缓冲+积压可观测、丢弃必须计数可见。不可直搬：样本环的无声丢弃、
10 ms 回调尺度、输出修剪的无害性假设（云端丢的是输入侧或已合成块，
语义不同，须单独论证）。

## 8. 迁移映射（A 直接借鉴 / B 改接口 / C 只借思想重实现 / D 不适合 / E 需实测）

| RVC Studio 技术 | 源码位置 | RVCLink 对应 | 判断 |
|---|---|---|---|
| 回调与推理解耦 | audio_callback:2534 / _worker_loop:2633 | TCP 接收线程与推理 worker 分离 | A 思想直接借鉴，已实施 |
| RingBuffer 样本环 | _AudioRingBuffer:131 | 有界块队列（带 seq/时长/计数） | C 重新实现为块队列 |
| 独立推理 worker | :2452/:2633 | 云端单 worker FIFO | A，已实施 |
| 输入积压监控 | write_and_len 返回丢弃/水位 | 队列深度+积压 ms+峰值入 STATS | A，已实施 |
| 输出积压修剪+淡化 | trim_to:238 / write_and_trim:283 | 输出队列满丢最旧块（无淡化，块级） | B/E：丢块已实施，淡化需听测，未做 |
| 欠载淡出/淡入 | :2564-2582 | 客户端播放已有 decay_tail/fade_in | A 客户端已有，不重复 |
| 时钟漂移处理 | 仅修剪，无估计 | 客户端自适应抖动缓冲已有 | D 无可搬实现 |
| worker 异常停流 | :2673 | 云端单块异常丢块计数、流继续 | D 不适合云端长连接，刻意不同 |

风险与验证：见 `RVCLink_Cloud_Architecture_Design.md` 与
`Phase1_Cloud_Decoupling_Report.md`（压力测试与回滚）。
