# RVCLink 云端架构设计（阶段一：生产者/消费者解耦）

## 1. 改造前架构与串行阻塞证据

改造前 `src/server/rvc_server.py`（pre-phase1 备份
`backups/pre-phase1-20261217.tar.gz`）：`ThreadingTCPServer` 每连接一个
handler 线程，`handle()` 循环 `recv_message → dispatch → _on_audio`，
`_on_audio` 在同一线程内同步 `run_engine(...)` 推理、同步 `send(AUDIO_OUT)`，
返回后才 recv 下一帧。阻塞点三处叠加：

1. 推理（实测 2080 Ti 约 21 ms/块，波动或弱卡更高）期间不收网络数据；
2. TCP 发送阻塞（隧道/客户端慢）期间不收、不推理；
3. PING/CONFIG/SET_MODEL 排在音频帧后，RTT 被推理污染
   （基线实测：突发 10 块后 PONG 等待 504 ms，见 performance/baseline.json）。

且多连接可同时进 engine（靠 adapter 内部锁串行），旧连接排队音频可能
在新连接后继续处理，滚动上下文/SOLA 状态跨会话串扰。

客户端侧其实已解耦（麦克风回调→发送队列 drop-oldest→发送线程；
接收线程→抖动缓冲→输出回调，`src/client/app.py`），短板只在云端。

## 2. 目标架构（已实施）

```text
TCP 接收线程(handler)          推理 worker(每会话1个)         发送线程(sole writer)
 recv+协议解析+seq检查   ──▶  有界输入队列(12块)  ──▶  run_engine  ──▶ 有界输出队列(12块) ──▶ sendall
 只入队,立即返回              FIFO,单实例顺序操作        控制帧优先车道(PONG/STATS…)
 CONFIG快照随块入队            SET_MODEL/DELETE/reset     音频帧严格FIFO,满丢最旧
                              作为FIFO控制任务入队
```

部署模型不变：一用户一实例一活跃会话。`RVCServer.register_session`
（rvc_server.py:1023）发会话代次 `session_id`；新 HELLO 认证成功即
supersede 旧会话（停其线程、弃其队列、关其 socket），旧 worker 在
取任务与推理后两处检查 `_active`，旧块绝不进入新会话。
新会话首个 worker 任务是 `engine.reset_stream()`（adapter:962），
清滚动上下文/SOLA/门限/去齿音/咬字 priming，不动模型与参数。

## 3. 队列设计

- `_JobQueue`（:94）输入：容量 12 块（`--audio-queue-blocks` /
  `RVC_AUDIO_QUEUE_BLOCKS` 可调）。本地同款块 0.26 s ⇒ 约 3.1 s 上限。
  选 12 而非更小：网络卡顿后突发到达时推理以约 21 ms/块追赶
  （约 12 倍实时），3 s 内积压 250 ms 即可排空，丢语音不划算；
  只有持续慢于实时才触发丢弃。连续性优先于延迟（产品取向）。
- `_OutQueue`（:165）输出：音频车道容量 12 块 FIFO；控制车道优先
  （PONG/STATS/MODEL_STATE/ERROR/READY/MODELS/UPLOAD_STATE），
  RTT 不再被音频积压污染；音频间严格保序，控制帧可超车（客户端
  dispatch 本就按类型分发，waiter 机制不受影响）。
- 两队列都监控：深度、音频深度、积压毫秒（按块时长求和）、峰值、
  累计丢弃；随 STATS 的 `pipeline` 字段上报，丢弃同时打 warning 日志。
- 控制任务（SET_MODEL/MODEL_DELETE/reset）永不丢弃，与音频同 FIFO：
  切换前的块用旧模型、之后的用新模型，语义确定；且与推理同线程，
  有状态模型永不被并发操作。

## 4. 过载策略论证（A 保留全部 / B 丢过期 / C 丢弃后重同步）

- A 背压保留：持续过载时延迟无界增长（基线 p95 1766 ms 且继续涨），
  且接收线程等队列空间等于恢复串行阻塞。否决。
- C 丢弃+上下文重建：需要 adapter 暴露 F0/SOLA/滚动上下文重建语义，
  阶段一不改 SOLA/上下文算法（任务书第十部分），且重建本身会产生
  过渡静音。暂缓，待有真实过载数据再评估。
- B 高阈值丢最旧（已选）：仅当积压 >12 块（约 3.1 s，远超客户端
  抖动缓冲上限、客户端本来就会 trim 掉）才丢最旧块。丢输入块会让
  滚动窗口时间线跳变，SOLA 交叉淡化吸收接缝，可能缺音节——但该音频
  已陈旧到客户端不会播，继续推理只会推迟新鲜音频。丢弃计数/日志/
  STATS 三处可见，绝不静默。输出队列同理丢最旧已合成块。
- 正常工况（推理 21 ms vs 块 260 ms）队列深度 0–1，策略永不触发。

## 5. 序号、时间戳与统计

- 序号：沿用协议已有 `seq`（客户端递增），不改协议版本；
  新增 `session_id` 代次防重连混淆；服务端检测 gap/重复/乱序并计数。
- 每块服务端单调时钟打点：接收（recv 返回）→ 入队 → 推理开始/结束
  → 输出入队 → 发送开始/结束。AUDIO_OUT meta 新增 `timing`
  （queue_wait_ms / inference_ms / engine_wall_ms / output_wait_ms）
  与 `session_id`，旧客户端忽略未知字段，向后兼容。
  send_ms 与 server_total_ms 在发送完成后记入统计（无法塞进本帧）。
- STATS 新增 `pipeline`：收/处理/发/丢弃（入/出/停机）/推理错误/
  发送错误/seq 异常/过载次数、两队列快照、queue_wait/inference/
  output_wait/send/server_total 的 p50/p95/p99/max（近 512 块内存环，
  无逐块磁盘 I/O）。
- 客户端：发送前打单调戳存 seq 映射，接收时算 `client_roundtrip_ms`，
  播放入队时记 `buffered_ahead_ms`/估计等待（protocol_client.py:242 起；
  app.py 只记录不改变播放行为）。跨机器单调时钟绝不相减；
  RTT 不等同单向延迟，文档与字段命名均按此口径。
- 实际播放开始时刻：块在客户端字节缓冲中合并，逐块精确时刻不可靠
  测量，只给估计等待并明确标注 estimated，不冒充实测。

## 6. 异常、断线、重连、清理

- 单块推理异常：计数 + ERROR 帧，worker 继续下一块（adapter 内部
  异常仍按原逻辑回退直通并在 engine_status 明示，不变）。
- 发送失败：计数、关 socket 解阻塞接收线程，会话整体清理。
- 断线/BYE/被 supersede：先给发送线程 0.3 s  flush 控制帧
  （如 auth_failed），再停 worker/sender、弃队列并计数、join 2 s。
- 上传（UPLOAD_*）仍在接收线程写盘：上传与变声同连接并发时，
  256 KiB 分块写盘可能短暂占用接收线程。阶段一未改（上传通常不在
  变声中进行），记录为已知限制，后续可独立线程化。
- CONFIG 在接收线程更新，但每块入队时快照配置，排队块不受后到
  CONFIG  retroactive 影响。

## 7. 未改动清单（阶段一边界）

模型/加载方式、FP16/FP32、CUDA Graph、GTCRN、效果机架、F0、SOLA
算法、滚动上下文算法、咬字算法、客户端 WASAPI/分块/播放缓冲策略、
SSH 隧道、UI、协议版本与帧格式：均未改。adapter 仅新增
`reset_stream()` 清状态方法；engine.py 直通引擎同名空实现。

## 8. 回滚

源码回退点：`backups/pre-phase1-20261217.tar.gz`（VM 工作区）；
云端回滚 = 重新部署旧版 `src/server/*.py` 并 restart（协议兼容，
新旧客户端/服务端可混搭：新字段均为可选）。队列容量可先用
`RVC_AUDIO_QUEUE_BLOCKS` 调大观察，不必回滚代码。
