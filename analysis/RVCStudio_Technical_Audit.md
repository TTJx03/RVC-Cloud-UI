# RVC Studio 技术审计（源码级）

审计对象：Mavic-png/rvc-ui-，本地检出 commit `896c4836`（2026-12-16），MIT。
方法：逐文件读源码并追调用链；未运行其引擎，未启动麦克风。证据等级：[源码已确认]/[部分实现]/[UI/配置存在]/[项目方报告]/[未找到实现]/[需实测]/[迁移风险]。

## 1. 模块地图
- `rvc_studio_qt.py`（7391行）UI；`rvc_engine.py`（3238行）实时引擎/音频回调/线程。
- `tools/fast_rtrvc.py`（1305行）FastRVC：精度、F0、声码器上下文、GPU Index、SineGen 注入。
- `tools/cuda_graph.py`（527行）图捕获/缓存/回退；`tools/fx_rack.py`（1235行）12效果器+6预设；`tools/fx_rack_widget.py` 机架UI。
- `tools/gtcrn_denoiser.py`+`tools/denoise/gtcrn_simple.onnx` GTCRN；`tools/torchgate/` 输出降噪；`tools/calibrator.py` 电平校准；`tools/offline_dialog.py` 离线转换（不迁移）。
- 依赖上游 RVC 底座（infer/ 等不在本仓库），FastRVC 继承 `rvc_for_realtime.RVC`。[源码已确认][迁移风险：与云端 EA 包 infer/rtrvc.py 接口需逐项核对]

## 2. 实时音频架构 [源码已确认]
- `_AudioRingBuffer`（rvc_engine.py:131）：float32 单声道、Lock、溢出丢最旧、`read_into` 零分配、`trim_to` 余弦交叉淡化修剪积压。
- 10ms 回调：`io_frame=max(64,int(zc))`（:2424，48kHz 时 480 帧），`audio_callback`（:2534）只做环形缓冲收发；独立 worker 线程（:2452）推理；输出 cushion 与积压修剪（:2653）；欠载淡入淡出、时钟漂移修剪均在回调/缓冲层。
- 延迟统计：`stream.latency` 硬件缓冲（:2478）+ 算法延迟估算（:819），非端到端实测。[部分实现]
- 锁：回调路径持 RingBuffer 锁做切片拷贝，锁内无推理；另有 _cb/_eq/_hot/_scope 等多把锁，热切换用 RLock。[源码已确认]

## 3. 推理优化 [源码已确认，除注明外]
- 精度：`FastRVC.__init__`（fast_rtrvc.py:635）auto/fp16/fp32 三档；auto 时显存≥6GB 全 FP32（HuBERT+RMVPE+net_g 原生权重，`_Fp32ConfigProxy` is_half=False），低显存回落 HuBERT/RMVPE FP16 保 net_g FP32；`create_rmvpe_model`（:521）绕上游强制 half。
- 声码器上下文：`dec_left_pad/dec_right_pad`（:340-429）左右对称解码后裁切；右侧需前瞻帧，由既有重叠/lookahead 提供。
- pitch_corr（:374）：`(n_res_dec/dec_len)*(length/rl2)` 修正 formant+前瞻整数帧取整偏音。
- SineGen 泛音锁相+10ms U/V 平滑（:227 注入）、Flow 滑动一致噪声 cache_noise_z、RMVPE 逐帧置信度防半频、清音 f0=0 保留仅桥接≤30ms 微断层、protect 同源（文件头注释+实现）。
- GPU Index：`load_index_bundle`（:539）faiss 反序列化后转 GPU FP16 距离检索（`_search_index_gpu`:801），超限/失败回落 CPU faiss。[部分实现：index_rate=0 时不生效]
- 长静音快通路、padding_mask=None 省隐性同步：引擎/特征提取路径有实现。[源码已确认]
- SOLA：引擎侧搜索拼接与 RVCLink 服务端 SOLA 同类，参数不同。[需实测对比]

## 4. CUDA Graph [源码已确认][迁移风险]
`tools/cuda_graph.py`：`_CapturedCall.capture/replay`（:229/:271）、`_GraphCache` 按签名缓存多图（:329）、共享内存池、失败 `_fallback` 直跑（:376）、`disable_cuda_graphs` 全局禁用与 TDR 处理、模型/设备切换清缓存。动态形状靠多图缓存，块长变化触发新捕获。云端收益 [需实测]：当前云端单块推理已十几 ms，图捕获收益与兼容风险（驱动/50系/动态参数）须 A/B。

## 5. 效果机架 [源码已确认]
12 节点类：Gate/Compressor/DeEsser/SoftLimiter/VocalEQ/Exciter/Warmth/SchroederReverb/Delay/Chorus/VoiceSim 等（fx_rack.py:373-1093），均为真实 DSP（状态缓存、参数规格 FX_SPECS、前/后级 allow_pre 约束、旁通、热切换）。6 预设 FX_PRESETS（:168）参数与顺序完整：连麦清透/直播主播/直播清唱KTV/前级稳声干音/虚拟歌姬通透/极简原声，与宣传一致。机架接入引擎实时链（前后级分段执行）。处理耗时/额外延迟 [需实测]，混响/延迟尾音排空有实现。

## 6. 降噪 [源码已确认]
GTCRN ONNX 流式 FIFO 固定算法延迟 32ms（gtcrn_denoiser.py:29）；TorchGate 输出降噪；输入稳声/电平校准 calibrator。云端部署位置需权衡：前级降噪影响 F0/HuBERT，32ms 延迟计入端到端。

## 7. 宣传数字证据
| 数字 | 出处 | 测试代码 | 结论 |
|---|---|---|---|
| WASAPI 硬件缓冲 ~32ms | README:332, HANDOVER:173 | 无 | [项目方报告，未独立复现]；且仅硬件缓冲≠端到端 |
| 极速档总延迟 ~207ms | 宣传视频 | 无 | [项目方报告，未独立复现] |
| 单块推理 ~21.8ms（4070 SUPER） | README:252 | 无 | [项目方报告，未独立复现] |
| 音准 -54.9→-0.5 cents、Log-Mel -28.5% | README:251 | 无 | [项目方报告，未独立复现]；pitch_corr 代码本身已确认 |
tests/ 仅 updater/io、fx/dsp、engine/cuda 单元测试，无延迟/音准基准脚本。

## 8. RVCLink 现架构（对照）
```
麦克风(WASAPI非独占,设备率) → 客户端分块(sample_length,本地同款0.26s)
→ soxr重采样16kHz PCM → SSH隧道(paramiko) → 云端rvc_server(TCP8765)
→ rvc_engine_adapter: 滚动缓冲(extra上下文1.4-2.0s)+SOLA+噪声门+DeEsser+咬字pad
→ infer.rtrvc.RVC(HuBERT/RMVPE/net_g, tgt_sr40k) → 32kHz PCM回传
→ 客户端抖动缓冲(自适应300-500ms)+看门狗分级恢复 → 播放(WASAPI)
```
- 协议：common/protocol.py 帧+消息类型，AUDIO_IN 16k/AUDIO_OUT 32k，STATS 带 input_rms_db/inference_ms。
- 云端单连接串行处理音频块（rvc_server 接收循环内推理），无生产者/消费者队列——网络抖动与推理互相阻塞是主要稳定性短板。[源码已确认]
- 精度：随 EA 包默认（is_half 依包配置），无 FP32/FP16 策略层；Index 为 CPU faiss 且当前 index_rate=0 未用。
- 延迟统计：客户端 RTT ping + 服务端 inference_ms + 播放缓冲估算端到端，非逐块时间戳链。
