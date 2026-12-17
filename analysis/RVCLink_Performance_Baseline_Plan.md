# RVCLink 性能基线与测试计划（阶段一）

## 1. 口径与时钟域

- 客户端内部耗时：客户端单调时钟（发送戳→接收戳=往返，含网络+云端）。
- 云端内部耗时：服务端单调时钟分段（排队/推理/输出等待/发送/总计）。
- 两台机器单调时钟禁止相减；墙钟 `client_ts/server_ts` 只作粗对齐参考。
- RTT（PING/PONG）是往返，不等同单向网络延迟；不做单向估算宣称。
- 端到端 = 客户端往返 + 播放入队估计等待，标注为估计，不冒充精确值。
- 分位数：近 512 块滑动窗口，p50/p95/p99/max，服务端 STATS.pipeline
  与客户端 audio_timing_history 同口径。

## 2. 逐块时间戳字段

| 字段 | 记录点 | 时钟 |
|---|---|---|
| client 发送戳 | protocol_client.send_audio 发送前 | 客户端单调 |
| server 接收 | handler recv_message 返回 | 服务端单调 |
| server 入队 | _on_audio 构造 job | 服务端单调 |
| 推理开始/结束 | worker 调 run_engine 前后 | 服务端单调 |
| 输出入队 | worker 构造 AUDIO_OUT 帧 | 服务端单调 |
| 发送开始/结束 | sender sendall 前后 | 服务端单调 |
| client 接收 | protocol_client dispatch AUDIO_OUT | 客户端单调 |
| 播放入队 | app._on_audio_out 入抖动缓冲 | 客户端单调 |
| 播放开始 | 不可逐块可靠测量，给 buffered_ahead 估计 | — |

派生：queue_wait / inference（引擎自报）/ engine_wall / output_wait /
send / server_total（服务端）；client_roundtrip / buffered_ahead /
estimated_playback_wait（客户端）。

## 3. 改造前基线（已测，合成引擎）

脚本 `analysis/performance/bench_phase1.py`：真实 TCP 服务端+协议，
假引擎 sleep 模拟推理，测架构不测模型。结果 `baseline.json`：

| 场景 | 指标 | 改造前 |
|---|---|---|
| normal（推理20ms/60ms一块） | 块延迟 p50 / PING RTT | 20.8 ms / 20.8 ms |
| burst_then_ping（10块突发,推理50ms） | PING RTT / 块延迟 p95 | **504 ms** / 504 ms |
| sustained_overload（推理80ms/20ms一块×30） | 块延迟 p50/p95/max | 923 / **1766** / 1826 ms，无界增长 |

真实环境已知量（此前实测，非本轮）：块 0.26 s（本地同款）、
2080 Ti 推理约 20.5–22.9 ms/块、RTT 正常 36–47 ms、e2e 约 448–575 ms。
未测量：改造前云端排队时间（旧代码无此打点，无法事后补测，标记未测量）；
真实 GPU 上改造后分段耗时（待部署到实例后用 STATS.pipeline 采集）。

## 4. 改造后同脚本对比（after.json）

| 场景 | 指标 | 改造前 → 改造后 |
|---|---|---|
| normal | PING RTT | 20.8 → **0.68 ms**；块延迟 p50 20.8→21.1 ms（不变） |
| burst_then_ping | PING RTT | 504 → **0.31 ms**；10 块全出、保序，块延迟不变 |
| sustained_overload | 块延迟 p95/max | 1766/1826 → **958/1018 ms 有界**；30 进 20 出，丢 10 最旧，最新块必达 |

解读：正常工况延迟不增；突发时控制面（PING）不再被推理堵；
持续过载时以可观测丢弃换延迟有界。合成数据只证明架构行为，
不证明真实音质/真实推理延迟。

## 5. 压力与故障测试（tests/test_phase1_decoupling.py，9 项）

已覆盖并通过：突发+PING 超车与保序、timing 字段与 session_id、
输入队列满丢最旧+STATS 计数+最新必达、单块推理异常丢块续流、
新会话 supersede 旧会话（旧排队块不处理、reset 调用）、
seq gap/重复计数、队列单元（控制任务不丢、控制车道优先、容量界）、
分位数函数。

未覆盖/待真实环境：TCP 发送真阻塞（本机 socket 缓冲吸收，靠
_OutQueue 单元+设计保证，待隧道限速实测）、SSH 隧道中断重连、
长时间（小时级）内存/显存/线程泄漏、真实麦克风听感与游戏前台负载。
模拟与真实分开报告，模拟不证明音质。

## 6. 部署后采集计划

1. 云端更新服务端并 restart，客户端用新构建连入，选模型变声 2 分钟。
2. 看 STATS.pipeline：queue_wait p95 应接近 0（深度 0–1）；
   inference p50 与此前约 21 ms 一致（证明真推理非直通）；
   dropped_* 应为 0；overload_events 为 0。
3. 游戏前台+切窗 10 分钟，记录 RTT 与 last-1-minute underrun，
   与改造前同条件对比；出现丢弃时看日志 seq 与当时 RTT。
4. 断线重连一次，确认 session_id 递增、旧音频不串入、首块正常。
