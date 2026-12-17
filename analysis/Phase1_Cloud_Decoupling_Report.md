# 阶段一实施报告：云端生产者/消费者解耦 + 逐块时间戳

日期：2026-12-17。范围：只做云端解耦与逐块统计；FP32/CUDA Graph/
GTCRN/效果机架/声码器上下文等全部未动，待本阶段验证后再议。

## 1. 实际修改文件

| 文件 | 改动 |
|---|---|
| `src/server/rvc_server.py` | 三线程流水线：接收只入队、单 worker 推理、发送线程 sole writer；`_JobQueue`/`_OutQueue`/`_PipelineStats`；会话代次与 supersede；SET_MODEL/DELETE/reset 改 FIFO 控制任务；AUDIO_OUT 新增 timing/session_id；STATS 新增 pipeline；`--audio-queue-blocks`（默认 12） |
| `src/server/rvc_engine_adapter.py` | 新增 `reset_stream()` 清每流状态（滚动/SOLA/门限/去齿音/咬字 priming），算法与参数零改 |
| `src/server/engine.py` | 直通引擎 `reset_stream()` 空实现 |
| `src/client/protocol_client.py` | 逐块发送/接收打点、client_roundtrip、timing 历史（512）、播放入队记录接口 |
| `src/client/app.py` | _on_audio_out 记录 buffered_ahead（只记录，播放行为不变） |
| `tests/test_phase1_decoupling.py` | 新增 9 项架构/压力/故障测试 |
| `analysis/performance/bench_phase1.py` + baseline.json/after.json | 改造前后同脚本合成基准 |
| `analysis/` 四份文档 | 本报告 + RVC Studio 深挖 + 云端设计 + 基线计划 |

未改：协议版本/帧格式、模型与加载、FP16、F0、SOLA 算法、滚动上下文
算法、咬字、客户端音频策略、UI、隧道、部署脚本（新服务端参数有默认值，
旧 deploy.sh 直接可用）。

## 2. 架构前后

前：`recv → 推理 → send` 同线程串行（证据与基线见设计文档 §1）。
后：`接收线程 → 有界输入队列(12块≈3.1s) → 单推理 worker →
有界输出队列(12块,控制优先) → 发送线程`；一实例一活跃会话，
新会话 supersede 旧会话并 reset 流状态；过载高阈值丢最旧，
计数+日志+STATS 三处可见。

借鉴 RVC Studio 的是思想：生产者永不等待推理、单 worker 顺序操作
有状态模型、有界缓冲+积压可观测。未搬：样本环无声丢弃、10 ms 回调
尺度、输出修剪无害性假设、worker 异常停流（云端改为丢块续流）。
详见 `RVCStudio_Audio_Architecture_Deep_Analysis.md` §7–8。

## 3. 验证结果

- 合成基准（同脚本前后对比，performance/*.json）：
  突发后 PING RTT 504 → 0.31 ms；正常块延迟不变（p50 约 21 ms）；
  持续过载块延迟 p95 1766 → 958 ms 有界，最新块必达、保序。
- 阶段一测试 9/9 通过；集成+协议测试通过（合计 20/20）。
- 全量 discover：161 项中 156 通过，5 项为 VM 环境缺
  customtkinter/PortAudio 的既有导入错误，与本次改动无关
  （app.py 改动经 py_compile；需在 Windows 构建后实机确认）。
- 音频连续性：合成层保序/丢弃策略已验证；真实听感未验证。

## 4. 已验证 / 未验证

已验证：接收不被推理堵、回传不堵推理（队列隔离+单元测试）、
单 worker 保序、队列有界与过载计数、seq 异常计数、会话隔离与
reset、timing 字段完整、旧协议兼容（新字段可选）。
未验证：真实 GPU 实例部署后的分段耗时、隧道真阻塞、断线重连实机、
游戏前台长测、真实麦克风音质、Windows 新构建运行、上传与变声并发。

## 5. 已知风险

1. 丢输入块跳变滚动上下文时间线（仅 >3.1 s 积压时触发，SOLA 淡化
   吸收；若真实环境频繁触发，应先查推理为何慢于实时，而非调大队列）。
2. 控制帧超车音频：PONG/STATS 先于排队音频到达，客户端已按类型
   分发；若未来客户端假设全局顺序需注意。
3. 上传写盘仍在接收线程，与变声并发上传可能短暂占接收（已记录）。
4. worker 推理中无法中断：supersede 时在飞一块会跑完（结果丢弃），
   模型切换 warmup 期间新会话音频在队列等待、超限丢最旧。
5. 队列容量 12 为工程判断（追赶速度 vs 延迟上限），待真实
   STATS.pipeline 数据校准。

## 6. 回滚

- 源码：`backups/pre-phase1-20261217.tar.gz`（VM 工作区，改动前全量）。
- 云端：部署旧 `src/server/*.py` + restart 即回滚，协议兼容混搭。
- 软回退：`RVC_AUDIO_QUEUE_BLOCKS` 调大容量可先观察，不必回滚。

## 7. 下一步（需 Td 确认后执行）

1. 推送 GitHub 并触发 Windows 构建（客户端 timing 需新 EXE；
   服务端可先单独更新到实例验证 pipeline 统计）。
2. 实例实测：变声 2 分钟看 STATS.pipeline + 游戏切窗长测 + 重连。
3. 验证通过后再排下一阶段（声码器上下文/音准或效果机架，二选一）。

## 8. 实机验证记录（2026-12-17 16:49–16:56 CST，2080 Ti 新实例）

- 服务端单独更新（Td 确认「先只更新云端服务端验证」），旧文件备份
  在实例 `backup-pre-phase1-20261217/`。
- 首轮发现真实问题：包内无模型、未选模型直接流式时，首块触发
  管线懒加载（torch/faiss/infer 约 4 s），12 块队列填满丢弃
  seq 2、3（28/30，queue_wait max 3012.8 ms），日志有丢弃警告。
  修复：服务端启动后台线程 `engine.preload()` 预导入管线类
  （adapter 新增 preload，模型构造/warmup 仍在 set_model）。
- 修复后冷启动：listen 后 3.7 s 日志 `engine preload done`；
  第一轮会话 30/30 顺序正确、零丢弃/零错误，burst 后 PING
  RTT 0.631 ms，queue_wait p95 2.796 ms，output_wait p95
  0.105 ms，STATS.pipeline 完整。此时无模型（直通 0.3 ms），
  只证明管线机制；真实 RVC 推理待 Td 上传模型后复测。
- 同期部署审计：本次一键部署 5m27s = EA 包下载约 1.5 min +
  环境包下载约 1.7 min + 解压/校验约 0.3 min + pip 补装 av
  114 s。根因：ModelScope 仍托管旧环境包（245,909,434 B，
  SHA256 1ffc61fd…，无 av）；含 av 的完整包在本地
  （282,734,923 B，SHA256 56ae08e4…），新旧仅差 av 三项。
  客户端已加环境包哈希校验（不一致大声警告，仍走导入检查 +
  pip 补装兜底），待随下次构建发布。EA 包 tools/i18n 齐全，
  全部依赖导入 OK，磁盘 48 GB 空闲；models 为空、咬字干声
  未上传（新机器需重新上传/录制）。
- 17:10 Td 上传 SuanNai (52.7 MB) 后真实推理复测：mode=rvc，
  inference 19.3–21.5 ms，30/30 零丢弃，burst 后 PING 0.934 ms；
  首块推理 1021 ms（模型加载后首块 warmup），队列吸收无丢弃。
- 同期客户端三修（未构建）：咬字录音完成误报「录制已取消」
  （QDialog.close() 触发 rejected→cancel，判断顺序问题）；
  录音检测（时长<4 s 或峰值<-50 dBFS 不上传，状态显示秒数+
  峰值，对话框实时峰值）；模型上传进度条（模型卡内，MB+%）。
  咬字开关默认关已确认（config/adapter 默认 False，有测试）。
