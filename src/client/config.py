"""Client configuration, parameter definitions and presets.

Secrets policy
--------------
Passwords, the AutoDL token, the server auth token and private-key
*contents* are session-only: they live in memory while the client runs
and are **never** written to the JSON config file.  ``save_config``
strips every secret-looking key (see :data:`SECRET_KEYS`) even if the
caller passes one in, and ``load_config`` ignores such keys if a config
file somehow contains them.  A private-key *path* is not a secret and
may be persisted.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List

# --------------------------------------------------------------------------
# Parameter definitions: every parameter named in the specification.
# page: basic （基础） / rvc (RVC参数） / streaming （流式高级）
# --------------------------------------------------------------------------
PARAM_DEFS: List[dict] = [
    # --- 基础 -------------------------------------------------------------
    {"key": "response_threshold", "label": "响应阈值", "page": "basic",
     "min": -80.0, "max": 0.0, "step": 1.0, "default": -40.0, "unit": "dB",
     "desc": "噪声门: 低于此响度静音输出, 默认 -40; -60 近乎关闭门控, 静音时会有底噪"},
    {"key": "pitch_semitones", "label": "音调", "page": "basic",
     "min": -24.0, "max": 24.0, "step": 1.0, "default": 0.0, "unit": "半音",
     "desc": "音高偏移, 正数升调, 负数降调"},
    {"key": "gender_factor", "label": "性别因子", "page": "basic",
     "min": -1.0, "max": 1.0, "step": 0.05, "default": 0.0, "unit": "",
     "desc": "共振峰偏移方向: 正数偏女声, 负数偏男声 (由云端引擎解释)"},
    {"key": "index_rate", "label": "检索特征占比", "page": "basic",
     "min": 0.0, "max": 1.0, "step": 0.01, "default": 0.75, "unit": "",
     "desc": "RVC index 检索特征混合比例"},
    {"key": "loudness_factor", "label": "响度因子", "page": "basic",
     "min": 0.0, "max": 2.0, "step": 0.05, "default": 1.0, "unit": "x",
     "desc": "输出响度增益"},
    {"key": "sample_length", "label": "采样长度", "page": "basic",
     "min": 0.05, "max": 2.0, "step": 0.05, "default": 0.1, "unit": "秒",
     "desc": "每个流式音频块的时长, 越短延迟越低; >0.3 秒会明显卡顿/延迟"},
    {"key": "fade_in_out", "label": "淡入淡出", "page": "basic",
     "min": 0.0, "max": 200.0, "step": 5.0, "default": 20.0, "unit": "ms",
     "desc": "块间交叉淡化时长, 抑制拼接咔哒声"},
    {"key": "extra_inference_time", "label": "额外推理时长", "page": "basic",
     "min": 0.0, "max": 2.0, "step": 0.05, "default": 0.25, "unit": "秒",
     "desc": "每块额外送入推理的上下文时长, 提升质量但增加延迟"},
    {"key": "local_output_volume", "label": "本地输出音量", "page": "basic",
     "min": 0.0, "max": 1.5, "step": 0.01, "default": 1.0, "unit": "x",
     "desc": "本机播放音量 (不下发影响云端推理, 仅本地生效)"},
    # --- RVC 参数 ----------------------------------------------------------
    {"key": "filter_radius", "label": "中值滤波 filter_radius", "page": "rvc",
     "min": 0.0, "max": 7.0, "step": 1.0, "default": 3.0, "unit": "",
     "desc": "f0 中值滤波半径, 0 表示关闭"},
    {"key": "protect", "label": "保护清辅音 protect", "page": "rvc",
     "min": 0.0, "max": 0.5, "step": 0.01, "default": 0.33, "unit": "",
     "desc": "清辅音保护强度, 0.5 表示不保护"},
    {"key": "sid", "label": "说话人 sid", "page": "rvc",
     "min": 0.0, "max": 16.0, "step": 1.0, "default": 0.0, "unit": "",
     "desc": "多说话人模型的目标说话人编号"},
    # --- 流式高级 ----------------------------------------------------------
    {"key": "extra_frame", "label": "extra_frame 额外帧", "page": "streaming",
     "min": 0.0, "max": 10.0, "step": 1.0, "default": 2.0, "unit": "帧",
     "desc": "推理时额外携带的历史帧数"},
    {"key": "crossfade", "label": "crossfade 交叉淡化", "page": "streaming",
     "min": 0.0, "max": 0.15, "step": 0.01, "default": 0.05, "unit": "秒",
     "desc": "流式块重叠交叉淡化时长 (本地 RVC 默认 0.05 秒)"},
    {"key": "sola_search_window", "label": "SOLA 搜索窗", "page": "streaming",
     "min": 0.0, "max": 100.0, "step": 1.0, "default": 10.0, "unit": "ms",
     "desc": "SOLA 对齐搜索窗口大小"},
]

PARAM_BY_KEY: Dict[str, dict] = {p["key"]: p for p in PARAM_DEFS}

# Wire sample rates (2026-12-16 tunnel-jitter hardening): RTT spikes
# to 650-2236 ms drained the playback buffer while inference stayed
# ~21 ms.  48 kHz int16 mono is 96 KB/s each way through the paramiko
# SSH tunnel (Python encryption under game/Chrome CPU contention).
# HuBERT consumes 16 kHz anyway, so the mic is sent at 16 kHz
# (32 KB/s); the server returns 24 kHz (48 KB/s, 12 kHz Nyquist --
# acceptable high-frequency tradeoff for voice) and the client
# resamples to the output device rate locally.
WIRE_INPUT_SAMPLE_RATE = 16000
WIRE_OUTPUT_SAMPLE_RATE = 32000

# 效果机架定义（与 Qt 版 window.py FX_DEFS 一致）：RVC 推理后执行，
# 默认全关。params: (key, label, min, max, default, unit)
FX_DEFS = [
    ("deesser", "齿音抑制", [("amount", "抑制强度", 0, 100, 30, "%")]),
    ("eq", "三段人声 EQ", [("low_cut_hz", "低切", 20, 250, 80, "Hz"),
                           ("presence_db", "明晰 3.2k", -6, 6, 0, "dB"),
                           ("high_shelf_db", "高频 6.5k", -12, 6, 0, "dB")]),
    ("compressor", "轻压缩", [("threshold_db", "阈值", -36, 0, -18, "dB"),
                              ("ratio", "压缩比", 1, 8, 2.5, ":1"),
                              ("makeup_db", "补偿", 0, 12, 2, "dB")]),
    ("limiter", "软限幅", [("ceiling_db", "天花板", -6, -0.3, -0.5, "dB")]),
]


def fx_state(params):
    """补齐效果机架默认值，返回可直接下发的 fx 字典。"""
    fx = params.get("fx") if isinstance(params, dict) else None
    fx = dict(fx) if isinstance(fx, dict) else {}
    for name, _label, defs in FX_DEFS:
        node = dict(fx.get(name) or {})
        node.setdefault("enabled", False)
        for key, _l, _mn, _mx, default, _u in defs:
            node.setdefault(key, default)
        fx[name] = node
    return fx


# 云端注意事项（与 Qt 版 window.py NOTES_TEXT 一致）
NOTES_TEXT = (
    "1. 推荐镜像环境: PyTorch 2.1.2 / Python 3.10 / Ubuntu 22.04 / "
    "CUDA 11.8。如果所选平台没有预装上述环境, 开机后执行: "
    "pip install torch==2.1.2+cu118 torchvision torchaudio "
    "--index-url https://download.pytorch.org/whl/cu118"
    "(注: 部分网络下 download.pytorch.org 可能很慢或超时, "
    "优先选预装该镜像的平台/镜像)。\n"
    "2. 2080Ti 等老卡可能因驱动不支持高版本 CUDA 导致无法开机, "
    "优先选 3090 / 4090。\n"
    "3. 不同服务商的 SSH 地址格式、默认工作目录可能不同, "
    "选预设后仍需核对并粘贴自己的实际信息; 预设只预填提示和默认值, "
    "SSH 与工作目录都可再手动修改。从魔塔拉取包的逻辑通用, 不依赖特定服务商。\n"
    "4. 云端服务默认只监听服务器自己的 127.0.0.1:8765, 本机靠 SSH 隧道访问; "
    "不要把服务端口直接暴露到公网。AutoDL 自定义服务端口 "
    "(如 6006/6008) 是 HTTP 映射, 不能承载本协议的裸 TCP, 所以必须走 SSH 隧道。"
    "隧道会自动建立: 一键部署成功后自动建, 变声页测试连接/上传模型/开始变声时"
    "也会自动建 (令牌为空时还会自动从云端 token.txt 读取), 无需手动操作; "
    "也可点变声页「一键建立隧道」。连接失败会提示「隧道未建立」并提供一键建立。\n"
    "5. 一键部署会: 检测显卡 (仅推荐, 手动选择为准)、上传 server/ 与 common/、"
    "在服务器上按显卡类型下载 RVC 包并解压、"
    "自动识别真正的 RVC 根目录 (infer+configs 或 infer/modules 特征, "
    "处理嵌套与直接根目录两种布局)、安装依赖 (普通 Nvidia 先下载"
    "预置 .venv 并导入验证, 失败自动回退 pip)、生成新令牌并启动服务; "
    "令牌与端口会自动填入变声页并自动建立隧道 (令牌仅本次会话)。\n"
    "6. 服务端会尝试加载 RVC 包的推理管线; 加载失败时自动回退直通处理, "
    "并在连接状态/统计中给出具体原因。\n"
    "7. 模型文件 (.pth/.index) 上传到云端 models 目录, 单文件上限 2GB, 带 SHA-256 校验。\n"
    "8. 删除部署会停止服务并清空远程工作目录 (含下载的 RVC 包与云端模型), 操作前请确认已备份。\n"
    "9. 数据盘建议 50GB 以上; 部署约 3-6 分钟, 时间波动主要来自包下载速度。\n"
    "10. 音频设备优先选 WASAPI 版本且不要开独占 (切屏最稳); 变声中切换推理精度会重载云端模型, "
    "可能短暂卡顿, 建议开始变声前选好。\n"
    "11. 主控台会显示 CUDA Graph / 图预热 / 精度规则状态, 异常会弹窗; "
    "咬字算法默认关闭, 需先录制干声再开启。"
)


F0_METHODS = ["pm", "rmvpe", "fcpe"]
PRECISION_MODES = ["auto", "fp16", "fp32"]
DEFAULT_PRECISION_MODE = "auto"
DEFAULT_F0_METHOD = "rmvpe"

# Integer-valued parameters are sent to the server as ints.
INT_PARAMS = {"pitch_semitones", "filter_radius", "sid", "extra_frame"}

DEFAULT_PARAMS: Dict[str, float] = {p["key"]: p["default"] for p in PARAM_DEFS}

# --------------------------------------------------------------------------
# Presets: only streaming/latency-relevant keys change; voice identity
# parameters （音调/性别因子/检索特征占比…) are left alone.
# --------------------------------------------------------------------------
# extra_inference_time is past context: it drives clarity (咬字) but
# costs almost nothing -- measured on RTX 2080 Ti, inference only
# rose 18 -> 21 ms when extra went 0.25 -> 1.4 s (2026-12-15).
# So every preset carries generous context; presets differ mainly
# in sample_length (block latency), not in clarity.
PRESETS: Dict[str, Dict[str, float]] = {
    # crossfade/search stay wide even for small blocks: live
    # 2026-12-17, 极低延迟 with crossfade 0.01/search 5 ms sounded
    # effect-like, widening to 0.05/20 ms fixed it at the same
    # 0.05 s sample length.  The wider future window costs ~55 ms
    # emission delay, still far below the 平衡 block latency.
    "极低延迟": {"sample_length": 0.05, "extra_inference_time": 0.5,
                 "fade_in_out": 20.0, "extra_frame": 0.0,
                 "crossfade": 0.05, "sola_search_window": 20.0},
    "低延迟": {"sample_length": 0.1, "extra_inference_time": 0.8,
               "fade_in_out": 20.0, "extra_frame": 1.0,
               "crossfade": 0.05, "sola_search_window": 20.0},
    "平衡": {"sample_length": 0.25, "extra_inference_time": 1.0,
             "fade_in_out": 20.0, "extra_frame": 2.0,
             "crossfade": 0.05, "sola_search_window": 20.0},
    # Matches the user's local realtime_gui settings (2026-12-15):
    # sample 0.26 s, extra context 1.4 s.  Streaming-advanced values
    # are the local RVC defaults (EA realtime_gui, verified in code
    # 2026-12-17): crossfade 0.05 s, SOLA search fixed at one 10 ms
    # frame.  extra_frame has no local counterpart (local extra
    # context is extra_inference_time), so it stays 0.
    "本地同款": {"sample_length": 0.26, "extra_inference_time": 1.4,
                 "fade_in_out": 50.0, "extra_frame": 0.0,
                 "crossfade": 0.05, "sola_search_window": 10.0},
    "抗抖动": {"sample_length": 0.5, "extra_inference_time": 1.4,
               "fade_in_out": 40.0, "extra_frame": 4.0,
               "crossfade": 0.1, "sola_search_window": 40.0},
    "音质优先": {"sample_length": 1.0, "extra_inference_time": 1.5,
                 "fade_in_out": 60.0, "extra_frame": 6.0,
                 "crossfade": 0.15, "sola_search_window": 60.0},
}
PRESET_NAMES = list(PRESETS) + ["自动调优"]


def preset_for_latency(rtt_ms: float | None) -> str:
    """自动调优： pick a preset from measured round-trip latency."""
    if rtt_ms is None:
        return "平衡"
    if rtt_ms < 30:
        return "极低延迟"
    if rtt_ms < 80:
        return "低延迟"
    if rtt_ms < 150:
        return "平衡"
    return "抗抖动"


def apply_preset(params: Dict[str, Any], preset_name: str,
                 rtt_ms: float | None = None) -> Dict[str, Any]:
    """Return a new params dict with ``preset_name`` applied.

    ``自动调优`` resolves through :func:`preset_for_latency` first.
    """
    name = preset_for_latency(rtt_ms) if preset_name == "自动调优" else preset_name
    if name not in PRESETS:
        raise ValueError(f"unknown preset: {preset_name}")
    merged = dict(params)
    merged.update(PRESETS[name])
    return clamp_params(merged)


def clamp_params(params: Dict[str, Any]) -> Dict[str, Any]:
    """Fill defaults, clamp to defined ranges, coerce int parameters."""
    out: Dict[str, Any] = {}
    for definition in PARAM_DEFS:
        key = definition["key"]
        try:
            value = float(params.get(key, definition["default"]))
        except (TypeError, ValueError):
            value = definition["default"]
        value = max(definition["min"], min(definition["max"], value))
        out[key] = int(round(value)) if key in INT_PARAMS else value
    f0 = str(params.get("f0_method", DEFAULT_F0_METHOD)).lower()
    out["f0_method"] = f0 if f0 in F0_METHODS else DEFAULT_F0_METHOD
    mode = str(params.get("precision_mode",
                          DEFAULT_PRECISION_MODE)).lower()
    out["precision_mode"] = (mode if mode in PRECISION_MODES
                             else DEFAULT_PRECISION_MODE)
    fx = params.get("fx")
    out["fx"] = fx if isinstance(fx, dict) else {}
    return out


def build_server_config(params: Dict[str, Any],
                        extensions: Dict[str, Any] | None = None,
                        articulation_enabled: bool | None = None) -> dict:
    """Build the CONFIG dict sent to the server.

    ``articulation_enabled`` is the 变声页「启用咬字算法」switch
    (persisted top-level in the client config, not a slider param);
    it is sent as a top-level CONFIG key the server adapter reads.
    ``extensions`` remains a reserved hook forwarded untouched.
    """
    config = clamp_params(params)
    # Request reduced-rate downlink; old servers ignore unknown keys
    # and keep returning audio at the input rate (client reads the
    # AUDIO_OUT meta sample_rate either way).
    try:
        out_rate = int(params.get("output_sample_rate",
                                  WIRE_OUTPUT_SAMPLE_RATE))
    except (TypeError, ValueError):
        out_rate = WIRE_OUTPUT_SAMPLE_RATE
    config["output_sample_rate"] = (
        out_rate if 8000 <= out_rate <= 48000
        else WIRE_OUTPUT_SAMPLE_RATE)
    if articulation_enabled is None:
        articulation_enabled = params.get("articulation_enabled", False)
    config["articulation_enabled"] = bool(articulation_enabled)
    config["extensions"] = dict(extensions or {})
    return config


# --------------------------------------------------------------------------
# Persistence
# --------------------------------------------------------------------------
SECRET_KEYS = {
    "password", "ssh_password", "cloud_password", "autodl_token", "token",
    "server_token", "private_key", "private_key_contents", "api_key",
    "secret",
}


def _is_secret_key(key: object) -> bool:
    lowered = str(key).lower()
    if lowered in SECRET_KEYS:
        return True
    # Defence in depth: any future *_password / *_token / *secret* /
    # private-key-contents field is stripped too.  (cloud_key_path and
    # autodl_endpoint contain none of these markers and persist fine.)
    return (
        "password" in lowered
        or lowered.endswith("_token")
        or "secret" in lowered
        or "private_key" in lowered
        or lowered.endswith("_api_key")
    )

# GPU package selection （云端页）.  Keep these strings in sync with
# client/cloud.py (GPU_TYPE_NORMAL / GPU_TYPE_50); a unit test asserts it.
GPU_TYPE_NORMAL = "普通 Nvidia"
GPU_TYPE_50 = "50 系"
GPU_TYPES = [GPU_TYPE_NORMAL, GPU_TYPE_50]
DEFAULT_GPU_TYPE = GPU_TYPE_NORMAL


def normalize_gpu_type(value: object) -> str:
    """Canonicalise a GPU-type value from config/GUI to a known option."""
    text = str(value or "").strip()
    if text in GPU_TYPES:
        return text
    lowered = text.lower().replace(" ", "")
    if lowered in ("50系", "50", "nvidia50", "50x0", "rtx50", "50series"):
        return GPU_TYPE_50
    return DEFAULT_GPU_TYPE


DEFAULT_CONFIG: Dict[str, Any] = {
    "server_host": "127.0.0.1",
    "server_port": 8765,
    "mic_device": "",
    "output_device": "",
    # 桥接模式单独记设备（Mix 等输入通道），不和云端输出共用
    "bridge_device": "",
    "wasapi_exclusive": False,
    # 咬字算法 switch （变声页）; persisted, sent in CONFIG.
    "articulation_enabled": False,
    "local_models_dir": "",
    "cloud_host": "",
    "cloud_port": 22,
    "cloud_user": "root",
    "cloud_key_path": "",
    "cloud_install_dir": "/root/autodl-tmp/rvc-cloud",
    # Provider preset （云端页预设栏）: AutoDL / 优云智算 / 自定义配置.
    # Presets only prefill hints/defaults; all fields stay editable.
    # Keep strings in sync with client/cloud.py CLOUD_PRESETS.
    "cloud_preset": "AutoDL",
    # RVC package download URL (editable; empty = GPU-type default).
    "cloud_package_url": "",
    # Prebuilt env-pack (.venv tarball) URL, optional/editable.
    # None = never saved (prefill GPU default: cu118 pack for normal
    # Nvidia, empty for 50-series); "" = user cleared it (pip path).
    "cloud_env_pack_url": None,
    "gpu_type": DEFAULT_GPU_TYPE,
    "tunnel_local_port": 8765,
    "autodl_endpoint": "",
    "params": dict(DEFAULT_PARAMS, f0_method=DEFAULT_F0_METHOD,
                       precision_mode=DEFAULT_PRECISION_MODE),
}


def app_base_dir() -> Path:
    import sys
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / ".rvccloud"
    return Path.home() / ".rvccloud"


def default_config_path() -> Path:
    override = os.environ.get("RVCLINK_CONFIG")
    if override:
        return Path(override)
    return app_base_dir() / "config.json"


def _strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _strip_secrets(v) for k, v in obj.items()
                if not _is_secret_key(k)}
    if isinstance(obj, list):
        return [_strip_secrets(v) for v in obj]
    return obj


def save_config(config: Dict[str, Any], path: Path | None = None) -> Path:
    """Save config JSON with all secrets stripped. Returns the path."""
    path = Path(path) if path else default_config_path()
    clean = _strip_secrets(dict(config))
    if "gpu_type" in clean:
        clean["gpu_type"] = normalize_gpu_type(clean["gpu_type"])
    if "articulation_enabled" in clean:
        clean["articulation_enabled"] = bool(clean["articulation_enabled"])
    if isinstance(clean.get("params"), dict):
        clean["params"] = clamp_params(clean["params"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def load_config(path: Path | None = None) -> Dict[str, Any]:
    """Load config JSON merged over defaults; secrets are ignored."""
    path = Path(path) if path else default_config_path()
    merged = dict(DEFAULT_CONFIG)
    merged["params"] = dict(DEFAULT_CONFIG["params"])
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        if isinstance(raw, dict):
            raw = _strip_secrets(raw)
            params = raw.pop("params", None)
            merged.update(raw)
            if isinstance(params, dict):
                merged["params"].update(params)
    merged["params"] = clamp_params(merged["params"])
    merged["articulation_enabled"] = bool(
        merged.get("articulation_enabled", False))
    merged["gpu_type"] = normalize_gpu_type(merged.get("gpu_type"))
    return merged


