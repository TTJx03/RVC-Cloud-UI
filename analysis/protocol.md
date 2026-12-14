# RVCLink 协议分析（干净室重构）

## 分析边界（重要）

- 本重构是**干净室实现**：只依据用户提供的书面规格
  （`Muse-RVC-Cloud-Task.md`）和下文列出的归档元数据事实编写。
- 原版 `_internal/payload.enc` 是自定义 `RVCLENC1` 加密载荷
  （148,961 字节），**未被解密、破解或解析**；`RVCLink.exe`
  **未被运行**；没有复制任何提取出的原版代码。
- 因此：消息**类型常量**来自规格（见下表，逐字采用）；**帧格式、
  字段结构是本重构自己的设计**，在本文档中完整定义。它与原版私有
  协议不保证互通——客户端与服务端必须成对使用本重构版本。

## 已核实的归档事实

| 项目 | 值 |
|---|---|
| 分卷合并 | `RVCLink-win64-combined.zip`（由 .z01 + .zip 合并） |
| 条目数 | 1231，解压后约 98.9 MB |
| 打包方式 | PyInstaller onedir，Python 3.12 |
| `RVCLink.exe` | 4,486,891 字节，sha256 `89e6394c5fc3afde6cb0dc66d6acc685be17e7aac66515b3f6881bbd8b2d5120` |
| 捆绑依赖（据归档清单） | tkinter、sounddevice、soxr、numpy、paramiko、cryptography |
| `_internal/payload.enc` | 148,961 字节，自定义加密，未解密 |

这些事实只用于确认技术栈（Tkinter GUI、sounddevice 音频、soxr
重采样、paramiko SSH），与本重构的选型一致；原始文件未被修改。

## 消息类型（规格给定）

| 值 | 名称 | 方向 | 用途 |
|---|---|---|---|
| 1 | HELLO | 客户端→服务端 | 令牌认证 |
| 2 | READY | 服务端→客户端 | 认证成功 + 服务端能力/引擎/模型列表 |
| 3 | AUDIO_IN | 客户端→服务端 | 麦克风 PCM（int16 单声道） |
| 4 | AUDIO_OUT | 服务端→客户端 | 处理后 PCM |
| 5 | CONFIG | 客户端→服务端 | 下发全部参数 |
| 6 | STATS | 服务端→客户端 | CONFIG 确认 + 推理耗时等统计 |
| 7 | PING | 客户端→服务端 | 延迟探测 |
| 8 | PONG | 服务端→客户端 | 回显 id/时间戳 |
| 9 | ERROR | 服务端→客户端 | 错误码 + 可读消息 |
| 10 | BYE | 客户端→服务端 | 干净断开 |
| 11 | MODELS_REQ | 客户端→服务端 | 请求云端模型列表 |
| 12 | MODELS | 服务端→客户端 | 模型列表（名称/来源/大小/状态） |
| 13 | SET_MODEL | 客户端→服务端 | 切换当前模型 |
| 14 | MODEL_STATE | 服务端→客户端 | 切换/删除结果 |
| 15 | UPLOAD_BEGIN | 客户端→服务端 | 声明文件名/大小/SHA-256 |
| 16 | UPLOAD_CHUNK | 客户端→服务端 | 文件分块（二进制尾） |
| 17 | UPLOAD_END | 客户端→服务端 | 结束上传，触发校验 |
| 18 | UPLOAD_STATE | 服务端→客户端 | ready/receiving/complete/error |
| 19 | MODEL_DELETE | 客户端→服务端 | 删除云端模型 |

## 帧格式（本重构设计）

```
+----------------+----------------+-------------------------------+
| length (4B BE) | type (1B)      | payload (length 字节)         |
+----------------+----------------+-------------------------------+
payload:
+------------------+----------------------+---------------------+
| json_len (4B BE) | JSON 头 (UTF-8 对象) | 二进制尾 (可空)      |
+------------------+----------------------+---------------------+
```

- 统一载荷格式：所有消息都是「JSON 头 + 可选二进制尾」。
  AUDIO_* 的二进制尾是 int16 PCM，UPLOAD_CHUNK 的是文件字节。
- 上限：单帧载荷 ≤ 16 MiB，JSON 头 ≤ 1 MiB；超限/未知类型/截断帧
  一律以 `ProtocolError` 断开，避免内存耗尽与错位解析。
- `recv_exact` 区分「帧间干净 EOF」（返回 None）与「帧中截断」
  （抛错）。实现见 `src/common/protocol.py`，含
  `encode_frame/decode_payload/send_message/recv_message`。

## 各消息字段

- **HELLO** `{token, client, protocol_version}` →
  **READY** `{server_version, protocol_version, sample_rate:48000,
  channels:1, sample_format:"int16", engine, models:[...],
  capabilities:[...]}`。令牌错误回 **ERROR**
  `{code:"auth_failed"}` 并断开；未认证发送其它消息回
  `auth_required` 并断开。令牌比较使用 `hmac.compare_digest`。
- **CONFIG** `{config:{...全部参数..., extensions:{}}}` →
  **STATS** `{config_applied:true, config:{回显}, inference_ms,
  audio_frames, current_model, engine, server_ts}`。
  参数键见 `src/client/config.py` 的 `PARAM_DEFS`
  （response_threshold、pitch_semitones、gender_factor、index_rate、
  loudness_factor、sample_length、fade_in_out、extra_inference_time、
  f0_method=pm/rmvpe/fcpe、local_output_volume、filter_radius、
  protect、sid、extra_frame、crossfade、sola_search_window）。
  `extensions` 是预留扩展钩子，原样转发给引擎；**咬字算法未实现**。
- **PING** `{id, client_ts}` → **PONG**
  `{id, client_ts, server_ts, inference_ms}`，客户端据此测往返延迟。
- **MODELS** `{models:[{name, source:"云端", size, state,
  files:[...], has_index}], current_model}`。服务端扫描模型目录：
  `.pth` 为模型，同名 `.index` 折叠进同一条目；无 `.pth` 的
  `.index` 状态为「缺少.pth」；当前模型状态为「已加载」。
- **SET_MODEL** `{name}` → **MODEL_STATE**
  `{name, ok, state, has_index, engine, message}`，随后推送 MODELS。
- **UPLOAD_BEGIN** `{name, size, sha256}` → **UPLOAD_STATE**
  `{state:"ready", received:0, size}`；每块 **UPLOAD_CHUNK**
  （二进制尾，客户端 256 KiB/块）回 `{state:"receiving", received}`；
  **UPLOAD_END** 后服务端校验总大小与 SHA-256，原子改名落盘，
  回 `{state:"complete", ok:true}` 并推送 MODELS；校验失败删除
  `.part` 临时文件并回 `{state:"error", message}`。
  文件名只接受 `.pth`/`.index` 纯文件名（拒绝路径/穿越/隐藏文件），
  单文件上限 2 GiB。
- **MODEL_DELETE** `{name}` → 删除 `.pth`+同名 `.index`，
  回 MODEL_STATE 并推送 MODELS。
- **AUDIO_IN** `{seq, sample_rate, channels:1, client_ts}` + PCM →
  **AUDIO_OUT** `{seq, sample_rate, inference_ms, server_ts,
  client_ts}` + PCM；每 50 帧额外推送一次 STATS。
- **ERROR** `{code, message}`；**BYE** `{}` 后关闭。

## 引擎与推理边界

服务端引擎可插拔（`src/server/engine.py`）：默认是 NumPy 直通引擎
（响应阈值门限 + 重采样变调 + 响度），用于验证整条链路；
**不内置真实 RVC 推理**。真实推理需在云端用户自己的 RVC 环境
（PyTorch + RVC 管线 + HuBERT/RMVPE 权重 + 目标模型）中提供适配器，
通过环境变量 `RVC_ENGINE_MODULE=模块:类` 或
`/路径/adapter.py:类` 加载，接口为
`process_audio(pcm, config, sample_rate)` 与可选 `set_model()`。

## 部署与隧道

云端页经 SSH（paramiko）上传 `src/server/` + `src/common/` 到安装
目录（默认 `/root/autodl-tmp/rvc-cloud`），运行 `deploy.sh install`
（venv + numpy、生成 `token.txt` 权限 600），再 `deploy.sh restart`
以 nohup + pid 文件启动。服务默认只监听 `127.0.0.1:8765`，客户端
通过 paramiko 本地端口转发（SSH 隧道）连接，避免公网暴露。
SSH 主机密钥：先加载系统/用户 known_hosts；未知密钥弹窗显示指纹、
用户确认后才信任并保存；已知主机密钥变更一律拒绝。
