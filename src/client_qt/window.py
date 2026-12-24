"""PySide6 main window: 变声 / 参数 / 云端.

Presentation only -- every action delegates to
``client_qt.adapter.Backend`` which calls the existing core modules.
Blocking work runs in ``adapter.Worker`` QThreads; audio/receiver
threads reach widgets only through Qt signals.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame,
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QGraphicsOpacityEffect, QPlainTextEdit, QProgressBar, QPushButton,
    QScrollArea, QSlider,
    QStackedWidget, QTabWidget, QVBoxLayout, QWidget,
)

from . import adapter
from .adapter import Backend, cloud_mod, legacy
from .theme import build_qss, tokens_for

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


def _label(text, muted=False, bold=False, size=None, wrap=False):
    lab = QLabel(text)
    if muted:
        lab.setProperty("muted", "true")
        lab.setObjectName("Small")
    if bold:
        f = lab.font(); f.setBold(True); lab.setFont(f)
    if size:
        f = lab.font(); f.setPointSize(size); lab.setFont(f)
    lab.setWordWrap(wrap)
    return lab


def _btn(text, slot=None, kind="ghost"):
    btn = QPushButton(text)
    if kind == "primary":
        btn.setObjectName("Primary")
    elif kind == "danger":
        btn.setObjectName("Danger")
    if slot is not None:
        btn.clicked.connect(slot)
    return btn


def _card(title, desc=""):
    frame = QFrame(); frame.setObjectName("Card")
    outer = QVBoxLayout(frame)
    outer.setContentsMargins(14, 10, 14, 10)
    outer.setSpacing(2)
    if title:
        title_lab = QLabel(title); title_lab.setObjectName("SectionTitle")
        outer.addWidget(title_lab)
    if desc:
        outer.addWidget(_label(desc, muted=True, wrap=True))
    body = QWidget()
    body_layout = QVBoxLayout(body)
    body_layout.setContentsMargins(0, 4, 0, 0)
    body_layout.setSpacing(6)
    outer.addWidget(body)
    return frame, body_layout


def _row(*widgets, stretch_last=False):
    box = QWidget()
    lay = QHBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(6)
    has_stretch = False
    for i, w in enumerate(widgets):
        if isinstance(w, str):
            lay.addWidget(_label(w, muted=True))
        else:
            stretch = 1 if (isinstance(w, (QLineEdit, QComboBox))
                            or (stretch_last
                                and i == len(widgets) - 1)) else 0
            has_stretch = has_stretch or bool(stretch)
            lay.addWidget(w, stretch)
    if not has_stretch:
        lay.addStretch(1)
    return box


def _segmented(values, current, slot):
    box = QWidget()
    lay = QHBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0); lay.setSpacing(0)
    group = QButtonGroup(box); group.setExclusive(True)
    buttons = {}
    for value in values:
        btn = QPushButton(value)
        btn.setObjectName("SegBtn"); btn.setCheckable(True)
        btn.setChecked(value == current)
        btn.clicked.connect(lambda _c=False, v=value: slot(v))
        group.addButton(btn); lay.addWidget(btn)
        buttons[value] = btn
    return box, buttons



def _nav_icon(kind, color):
    """Simple line icon drawn with QPainter (no asset files / emoji)."""
    pix = QPixmap(36, 36)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color)); pen.setWidth(3)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    if kind == "voice":        # console: three faders
        for x, y in ((9, 13), (18, 22), (27, 10)):
            painter.drawLine(x, 6, x, 30)
            painter.setBrush(QColor(color))
            painter.drawEllipse(x - 4, y - 4, 8, 8)
            painter.setBrush(Qt.BrushStyle.NoBrush)
    elif kind == "params":     # sliders with knobs
        for y, x in ((10, 23), (18, 13), (26, 26)):
            painter.drawLine(5, y, 31, y)
            painter.setBrush(QColor(color))
            painter.drawEllipse(x - 4, y - 4, 8, 8)
            painter.setBrush(Qt.BrushStyle.NoBrush)
    else:                      # cloud outline
        painter.drawArc(5, 13, 15, 15, 90 * 16, 180 * 16)
        painter.drawArc(13, 7, 17, 17, 0, 180 * 16)
        painter.drawArc(21, 13, 12, 13, -90 * 16, 180 * 16)
        painter.drawLine(12, 28, 27, 28)
    painter.end()
    return QIcon(pix)



def _style_combo(combo):
    combo.setStyleSheet(
        "QComboBox{border:1px solid #555;border-radius:8px;"
        "padding:6px 10px;background:#2a2a2a;color:#eee}"
        "QComboBox:hover{border-color:#e75480}"
        "QComboBox::drop-down{border:none;width:24px}")
    return combo

class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.backend = Backend()
        self.b = self.backend
        self.s = self.b.state
        self.setWindowTitle("RVC Cloud — 云端实时变声")
        try:
            from client_qt.app_icon import icon_png_bytes
            _pix = QPixmap(); _pix.loadFromData(icon_png_bytes())
            if not _pix.isNull():
                self.setWindowIcon(QIcon(_pix))
        except Exception:
            pass
        self.resize(1220, 780)
        self.setMinimumSize(1020, 640)
        self._theme_mode = "dark"
        self._fields = {}          # state key -> QLineEdit
        self._param_widgets = {}   # key -> (slider, entry, definition)
        self._selected_model_key = None
        self._model_rows = {}
        self._local_current_model = None  # server-reported 已加载 stem
        self._deploy_running = False
        self._deploy_started_at = None
        self._deploy_step = ""
        self._ping_inflight = False
        self._articulation_recording = False
        self._input_level_db = None    # last server input_rms_db
        self._level_display = 0.0      # 0..1 meter position
        self._level_updated_at = 0.0
        self._page_fade = None
        self._build()
        self._wire_backend()
        self.apply_theme("dark")
        self.refresh_devices(silent=True)
        self.refresh_model_list()
        self._sync_cloud_fields()
        self._update_gpu_info()
        # Reflect a persisted local mode on first paint, not only
        # after a mode switch.
        self.cloud_conn_card.setVisible(self.mode == "cloud")
        self.nav_buttons["cloud"].setEnabled(self.mode == "cloud")
        if self.mode == "local" and self.s.get("local_rvc_root"):
            self._refresh_local_python()
        self.show_page("voice")
        self._ping_timer = QTimer(self)
        self._ping_timer.timeout.connect(self._ping_tick)
        self._ping_timer.start(2000)
        self._watchdog_timer = QTimer(self)
        self._watchdog_timer.timeout.connect(
            lambda: self.b.audio.watchdog_tick(self.b.streaming))
        self._watchdog_timer.start(500)
        self._deploy_timer = QTimer(self)
        self._deploy_timer.timeout.connect(self._deploy_tick)
        # Level-meter release/decay tick (presentation only; the value
        # itself only ever comes from server stats, never animated in).
        self._level_timer = QTimer(self)
        self._level_timer.timeout.connect(self._level_tick)
        self._level_timer.start(100)

    # ------------------------------------------------------------------ build
    def _build(self):
        root = QWidget(); root.setObjectName("Root")
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0); root_lay.setSpacing(0)
        body = QWidget()
        body_lay = QHBoxLayout(body)
        body_lay.setContentsMargins(0, 0, 0, 0); body_lay.setSpacing(0)
        body_lay.addWidget(self._build_nav())
        main = QWidget()
        main_lay = QVBoxLayout(main)
        main_lay.setContentsMargins(14, 10, 14, 8); main_lay.setSpacing(8)
        header = QHBoxLayout()
        header.addStretch(1)
        self.nav_buttons = {}
        page_group = QButtonGroup(self); page_group.setExclusive(True)
        for key, label in (("voice", "主控台"), ("params", "参数"),
                           ("cloud", "云端部署")):
            btn = QPushButton(label)
            btn.setObjectName("PageTab"); btn.setCheckable(True)
            btn.setIcon(_nav_icon(key, "#9a9a9a"))
            btn.setIconSize(QSize(18, 18))
            btn.clicked.connect(lambda _c=False, k=key: self.show_page(k))
            page_group.addButton(btn); header.addWidget(btn)
            self.nav_buttons[key] = btn
            if key == "cloud" and getattr(self, "mode", "cloud") != "cloud":
                btn.setVisible(False); btn.setEnabled(False)
        header.addStretch(1)
        self.conn_dot = QLabel("●")
        self.conn_pill_text = QLabel("未连接")
        pill = QFrame(); pill.setObjectName("StatusPill")
        self.conn_pill = pill
        pill_lay = QHBoxLayout(pill)
        pill_lay.setContentsMargins(11, 4, 11, 4); pill_lay.setSpacing(6)
        pill_lay.addWidget(self.conn_dot); pill_lay.addWidget(self.conn_pill_text)
        header.addWidget(pill)
        main_lay.addLayout(header)
        self.stack = QStackedWidget()
        self.pages = {}
        for key, builder in (("voice", self._build_voice_page),
                             ("params", self._build_params_page),
                             ("cloud", self._build_cloud_page)):
            scroll = QScrollArea(); scroll.setWidgetResizable(True)
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(0, 0, 6, 8); lay.setSpacing(10)
            builder(lay)
            lay.addStretch(1)
            scroll.setWidget(page)
            self.pages[key] = scroll
            self.stack.addWidget(scroll)
        main_lay.addWidget(self.stack, 1)
        body_lay.addWidget(main, 1)
        root_lay.addWidget(body, 1)
        status = QWidget(); status.setObjectName("StatusBar")
        status.setFixedHeight(26)
        status_lay = QHBoxLayout(status)
        status_lay.setContentsMargins(16, 0, 16, 0)
        self.status_label = _label("就绪", muted=True)
        status_lay.addWidget(self.status_label, 1)
        status_lay.addWidget(_label("令牌/密码仅存会话内存", muted=True))
        root_lay.addWidget(status)
        self.setCentralWidget(root)

    def _build_nav(self):
        nav = QWidget(); nav.setObjectName("Nav"); nav.setFixedWidth(214)
        lay = QVBoxLayout(nav)
        lay.setContentsMargins(12, 14, 12, 12); lay.setSpacing(3)
        logo_row = QHBoxLayout(); logo_row.setSpacing(8)
        mark = QLabel(); mark.setObjectName("LogoMark")
        mark.setFixedSize(32, 32)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        try:
            from client_qt.app_icon import icon_png_bytes
            _pix = QPixmap(); _pix.loadFromData(icon_png_bytes())
            if not _pix.isNull():
                mark.setPixmap(_pix.scaled(
                    32, 32, Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation))
            else:
                mark.setText("◉")
        except Exception:
            mark.setText("◉")
        logo_row.addWidget(mark)
        titles = QVBoxLayout(); titles.setSpacing(0)
        logo = QLabel("RVC Cloud"); logo.setObjectName("Logo")
        titles.addWidget(logo)
        titles.addWidget(_label(f"云端实时变声 · v{adapter.APP_VERSION}",
                                muted=True))
        logo_row.addLayout(titles); logo_row.addStretch(1)
        lay.addLayout(logo_row)
        lay.addSpacing(8)
        # Primary action pinned at the top of the sidebar (console style).
        self.start_button = QPushButton("▶  开始变声")
        self.start_button.setObjectName("StartBtn")
        self.start_button.clicked.connect(self.toggle_streaming)
        lay.addWidget(self.start_button)
        lay.addSpacing(8)
        self.mode = "cloud"  # always start in cloud mode
        mode_head = QLabel("模式"); mode_head.setObjectName("NavStatusHead")
        lay.addWidget(mode_head)
        lay.addSpacing(4)
        self.mode_buttons = {}
        mode_group = QButtonGroup(nav); mode_group.setExclusive(True)
        for key, label in (("cloud", "云端变声"),
                           ("local", "本地端手机变声")):
            btn = QPushButton(label)
            btn.setObjectName("ModeCard"); btn.setCheckable(True)
            btn.setChecked(self.mode == key)
            btn.setMinimumHeight(64)
            btn.clicked.connect(
                lambda _c=False, k=key: self._switch_mode(k))
            mode_group.addButton(btn); lay.addWidget(btn)
            self.mode_buttons[key] = btn
        lay.addSpacing(14)
        head = QLabel("状态"); head.setObjectName("NavStatusHead")
        lay.addWidget(head)
        lay.addSpacing(4)
        # Full status, wrapped -- sidebar has room, nothing truncated.
        self.nav_model = _label("未选择", wrap=True)
        self.nav_conn = _label("未连接", wrap=True)
        self.nav_tunnel = _label("未建立", wrap=True)
        self.nav_stream = _label("未开始", wrap=True)
        self.nav_device = _label("—", wrap=True)
        self.nav_output = _label("—", wrap=True)
        self.nav_conn_caption = None
        self.nav_tunnel_caption = None
        self.nav_status_rows = {}
        for caption, value in (("模型", self.nav_model),
                               ("云端", self.nav_conn),
                               ("SSH 隧道", self.nav_tunnel),
                               ("变声", self.nav_stream),
                               ("麦克风", self.nav_device),
                               ("音频输出", self.nav_output)):
            cap = QLabel(caption); cap.setObjectName("NavStatusHead")
            if caption == "云端":
                self.nav_conn_caption = cap
            elif caption == "SSH 隧道":
                self.nav_tunnel_caption = cap
            value.setObjectName("NavStatusValue")
            self.nav_status_rows[caption] = (cap, value)
            lay.addWidget(cap); lay.addWidget(value); lay.addSpacing(6)
        lay.addStretch(1)
        return nav

    def _entry(self, key, width=None, password=False, placeholder=""):
        edit = QLineEdit(str(self.s.get(key, "")))
        if password:
            edit.setEchoMode(QLineEdit.EchoMode.Password)
        if placeholder:
            edit.setPlaceholderText(placeholder)
        if width:
            edit.setFixedWidth(width)
        edit.textChanged.connect(lambda text, k=key: self._field_changed(k, text))
        self._fields[key] = edit
        return edit

    def _field_changed(self, key, text):
        self.s[key] = text

    def _set_field(self, key, text):
        self.s[key] = text
        edit = self._fields.get(key)
        if edit is not None and edit.text() != text:
            edit.blockSignals(True); edit.setText(text); edit.blockSignals(False)

    # ------------------------------------------------------------- voice page
    def _build_voice_page(self, lay):
        # Console card: current model, tunnel, latency, IN level -- one glance.
        card, body = _card("主控台")
        head = QHBoxLayout(); head.setSpacing(10)
        self.console_model_label = QLabel("未选择模型")
        self.console_model_label.setObjectName("ConsoleTitle")
        head.addWidget(self.console_model_label)
        self.tunnel_label = _label("SSH 隧道: 未建立", muted=True)
        self.tunnel_label.setToolTip(
            "点「一键建立隧道」, 或测试连接/上传模型/开始变声时会自动建立")
        head.addWidget(self.tunnel_label)
        head.addStretch(1)
        body.addLayout(head)
        stats = QHBoxLayout(); stats.setSpacing(18)
        self.latency_labels = {}
        self.stat_captions = {}
        for key, label in (("e2e", "端到端"), ("rtt", "网络往返"),
                           ("inference", "云端推理"), ("buffer", "播放缓冲"),
                           ("drops", "丢块 / 欠载")):
            cell = QHBoxLayout(); cell.setSpacing(6)
            name = QLabel(label); name.setObjectName("StatName")
            self.stat_captions[key] = name
            if key == "inference":
                self.inference_caption = name
            value = QLabel("—"); value.setObjectName("StatValue")
            cell.addWidget(name); cell.addWidget(value)
            stats.addLayout(cell)
            self.latency_labels[key] = value
        stats.addStretch(1)
        body.addLayout(stats)
        self.console_card = card
        lay.addWidget(card)

        lay.addWidget(self._device_status_card())
        lay.addWidget(self._local_card())
        card, body = _card("云端连接")
        self.cloud_conn_card = card
        self.token_entry = self._entry("server_token", password=True)
        self.token_toggle = _btn("显示", self._toggle_token)
        body.addWidget(_row("服务器", self._entry("server_host", 170),
                            "端口", self._entry("server_port", 80),
                            "令牌", self.token_entry, self.token_toggle,
                            stretch_last=False))
        self.voice_tunnel_button = _btn("一键建立隧道", self.cloud_toggle_tunnel)
        body.addWidget(_row(
            _btn("测试连接", self.test_connection, "primary"),
            self.voice_tunnel_button,
            _btn("设备列表", self.show_device_list),
            _btn("保存配置", lambda: self.save_config_ui()),
            _btn("载入配置", lambda: self.load_config_ui())))
        lay.addWidget(card)

        card, body = _card("模型")
        self.model_card = card
        self._model_card_body = body
        # One row list, two containers: cloud mode is compact with
        # no QScrollArea at all (build-65 style); local mode keeps
        # its height-limited scrolling list. _apply_model_list_
        # container() reparents the list on mode switch.
        self.model_list_widget = QWidget()
        self.model_list_layout = QVBoxLayout(self.model_list_widget)
        self.model_list_layout.setContentsMargins(0, 0, 0, 0)
        self.model_list_layout.setSpacing(4)
        self.model_list_scroll = QScrollArea()
        self.model_list_scroll.setWidgetResizable(True)
        self.model_list_scroll.setFrameShape(QFrame.NoFrame)
        self.model_list_scroll.setMaximumHeight(280)
        self.model_list_scroll.hide()
        body.addWidget(self.model_list_widget)
        self.import_model_btn = _btn("导入模型", self.import_model)
        self.delete_model_btn = _btn(
            "删除", self.delete_selected_model, "danger")
        body.addWidget(_row(
            self.import_model_btn,
            self._upload_btn(),
            _btn("使用", self.use_selected_model, "primary"),
            self.delete_model_btn,
            _btn("打开目录", self.open_models_dir),
            self._refresh_models_btn()))
        # Visible upload progress (was status-bar text only, easy to
        # miss during a multi-minute model upload).
        self.upload_progress_label = _label("", muted=True)
        self.upload_progress_bar = QProgressBar()
        self.upload_progress_bar.setRange(0, 100)
        self.upload_progress_bar.setValue(0)
        self.upload_progress_label.hide()
        self.upload_progress_bar.hide()
        body.addWidget(self.upload_progress_label)
        body.addWidget(self.upload_progress_bar)
        lay.addWidget(card)

        card, body = _card("音频设备与咬字")
        self.audio_card = card
        self.audio_card_title = card.findChild(QLabel, "SectionTitle")
        self.mic_combo = _style_combo(QComboBox()); self.output_combo = _style_combo(QComboBox())
        dev_grid = QGridLayout(); dev_grid.setSpacing(8)
        for col, (label, combo, key) in enumerate((
                ("麦克风输入", self.mic_combo, "mic_device"),
                ("音频输出", self.output_combo, "output_device"))):
            combo.currentTextChanged.connect(
                lambda text, k=key: self._device_changed(k, text))
            cell = QVBoxLayout(); cell.setSpacing(3)
            cell.addWidget(_label(label, muted=True))
            cell.addWidget(combo)
            dev_grid.addLayout(cell, 0, col)
            dev_grid.setColumnStretch(col, 1)
        self.dev_grid_widget = QWidget(); self.dev_grid_widget.setLayout(dev_grid)
        body.addWidget(self.dev_grid_widget)
        self.wasapi_check = QCheckBox("WASAPI 独占")
        self.wasapi_check.setChecked(bool(self.s["wasapi_exclusive"]))
        self.wasapi_check.toggled.connect(
            lambda v: self.s.__setitem__("wasapi_exclusive", bool(v)))
        self.articulation_check = QCheckBox("启用咬字算法")
        self.articulation_check.setStyleSheet(
            "QCheckBox::indicator{width:36px;height:20px;"
            "border-radius:10px;background:#555}"
            "QCheckBox::indicator:checked{background:#e75480}")
        self.articulation_check.setChecked(bool(self.s["articulation_enabled"]))
        self.articulation_check.toggled.connect(self._articulation_toggled)
        self.articulation_record_button = _btn(
            "录制干声", self.record_articulation_pad, "primary")
        self.articulation_record_button.setToolTip(
            "连接云端后点此对本地麦克风说话约 5 秒, 录完自动上传云端; "
            "打开「启用咬字算法」(需额外推理时长 > 0) 后选择模型开始变声")
        # The label reflects the CLOUD pad (what inference pins),
        # updated from server engine_status; unknown until connected.
        self.articulation_status = _label("云端干声: 未检测", muted=True)
        self.refresh_devices_btn = _btn(
            "刷新设备", lambda: self.refresh_devices())
        body.addWidget(_row(self.wasapi_check,
                            self.refresh_devices_btn,
                            self.articulation_check,
                            self.articulation_record_button,
                            self.articulation_status))
        # Acceleration status (official GUI enables these silently;
        # show them so a silently-off graph/precision is visible).
        self.accel_labels = {}
        accel_row = QHBoxLayout(); accel_row.setSpacing(18)
        for key, label in (("cuda_graph", "CUDA Graph"),
                           ("prewarm", "图预热"),
                           ("precision", "精度规则")):
            cell = QHBoxLayout(); cell.setSpacing(6)
            name = QLabel(label); name.setObjectName("StatName")
            value = QLabel("未检测"); value.setObjectName("StatValue")
            cell.addWidget(name); cell.addWidget(value)
            accel_row.addLayout(cell)
            self.accel_labels[key] = value
            if key == "precision":
                self.accel_precision_cell = cell
        accel_row.addStretch(1)
        self.accel_row_widget = QWidget(); self.accel_row_widget.setLayout(accel_row)
        body.addWidget(self.accel_row_widget)
        self._accel_warned = False
        self.device_note = _label("", muted=True, wrap=True)
        body.addWidget(self.device_note)
        lay.addWidget(card)

    # ------------------------------------------------------------ params page
    def _build_params_page(self, lay):
        card, body = _card("预设")
        grid = QGridLayout(); grid.setSpacing(6)
        self.preset_buttons = {}
        group = QButtonGroup(card); group.setExclusive(True)
        for idx, name in enumerate(adapter.PRESET_NAMES):
            btn = QPushButton(name)
            btn.setObjectName("PresetBtn"); btn.setCheckable(True)
            btn.setToolTip("只调整采样/流式参数, 不改变音色; 自动调优按网络往返延迟选择")
            btn.clicked.connect(
                lambda _c=False, n=name: self.apply_preset_ui(n))
            group.addButton(btn)
            grid.addWidget(btn, 0, idx)
            grid.setColumnStretch(idx, 1)
            self.preset_buttons[name] = btn
        body.addLayout(grid)
        lay.addWidget(card)

        card, body = _card("参数")
        self.param_tabs = QTabWidget()
        tabs = {}; counts = {}
        for key, label in (("basic", "基础"), ("rvc", "RVC参数"),
                           ("streaming", "流式高级")):
            page = QWidget()
            play = QGridLayout(page)
            play.setContentsMargins(4, 8, 4, 4)
            play.setHorizontalSpacing(22); play.setVerticalSpacing(10)
            for col in range(3):
                play.setColumnStretch(col, 1)
            tabs[key] = play; counts[key] = 0
            self.param_tabs.addTab(page, label)
        for definition in adapter.PARAM_DEFS:
            page = definition["page"]; idx = counts[page]
            tabs[page].addWidget(self._param_row(definition),
                                 idx // 3, idx % 3)
            counts[page] += 1
        for play in tabs.values():
            play.setRowStretch(play.rowCount(), 1)
        body.addWidget(self.param_tabs)
        lay.addWidget(card)

        # F0 / precision in their own card, separated from sliders.
        card, body = _card("音高算法与推理精度")
        self.f0_card_title = card.findChild(QLabel, "SectionTitle")
        grid = QGridLayout(); grid.setSpacing(12)
        f0_cell = QWidget(); flay = QVBoxLayout(f0_cell)
        flay.setContentsMargins(0, 0, 0, 0); flay.setSpacing(4)
        flay.addWidget(_label("音高算法", bold=True))
        self.f0_combo = _style_combo(QComboBox())
        self.f0_combo.addItems(adapter.F0_METHODS)
        self.f0_combo.setCurrentText(self.s["params"]["f0_method"])
        self.f0_combo.currentTextChanged.connect(self._f0_changed)
        flay.addWidget(self.f0_combo)
        flay.addWidget(_label(
            "pm: 最快, 精度一般, 适合低延迟\n"
            "rmvpe: 较准/较稳, 速度适中, 适合日常用\n"
            "fcpe: 最准/最稳, 稍慢, 语气转折更自然, "
            "说话时音高更稳定, 不会突然跳", muted=True, wrap=True))
        grid.addWidget(f0_cell, 0, 0)
        prec_cell = QWidget(); play2 = QVBoxLayout(prec_cell)
        play2.setContentsMargins(0, 0, 0, 0); play2.setSpacing(4)
        play2.addWidget(_label("推理精度", bold=True))
        self.precision_combo = _style_combo(QComboBox())
        self.precision_combo.addItems(adapter.PRECISION_MODES)
        self.precision_combo.setCurrentText(
            self.s["params"].get("precision_mode", "auto"))
        self.precision_combo.currentTextChanged.connect(
            self._precision_changed)
        play2.addWidget(self.precision_combo)
        play2.addWidget(_label(
            "auto: 自动选择, 按官方显卡规则 (新卡 FP16, "
            "Pascal/16 系 FP32)\n"
            "fp16: 半精度, 显存低, 速度稍快, 音质略差\n"
            "fp32: 全精度, 音质更好, 显存更高, 延迟多约 10ms; "
            "切换会重载云端模型", muted=True, wrap=True))
        self.prec_cell = prec_cell
        grid.addWidget(prec_cell, 0, 1)
        grid.setColumnStretch(0, 1); grid.setColumnStretch(1, 1)
        body.addLayout(grid)
        lay.addWidget(card)
        lay.addWidget(self._fx_card())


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

    def _fx_state(self):
        fx = self.s["params"].setdefault("fx", {})
        for name, _label, params in self.FX_DEFS:
            node = fx.setdefault(name, {"enabled": False})
            for key, _l, _mn, _mx, default, _u in params:
                node.setdefault(key, default)
        return fx

    def _fx_card(self):
        card, body = _card("效果机架（RVC 推理后，云端执行，默认全关）")
        self.fx_title_label = card.findChild(QLabel, "SectionTitle")
        fx = self._fx_state()
        self._fx_checks = {}
        self._fx_sliders = {}
        preset_row = QHBoxLayout()
        for label, preset in (("极简原声", "minimal"),
                              ("连麦清透", "clear"),
                              ("全部关闭", "off")):
            btn = QPushButton(label)
            btn.clicked.connect(
                lambda _c=False, p=preset: self._fx_preset(p))
            preset_row.addWidget(btn)
        preset_row.addStretch(1)
        body.addLayout(preset_row)
        for name, label, params in self.FX_DEFS:
            row = QHBoxLayout()
            check = QCheckBox(label)
            check.setChecked(bool(fx[name].get("enabled")))
            check.toggled.connect(
                lambda v, n=name, l=label: self._fx_toggled(n, l, v))
            self._fx_checks[name] = check
            row.addWidget(check)
            for key, plabel, mn, mx, default, unit in params:
                row.addWidget(_label(plabel, muted=True))
                slider = QSlider(Qt.Horizontal)
                slider.setRange(0, 1000)
                value = float(fx[name].get(key, default))
                slider.setValue(int((value - mn) / (mx - mn) * 1000))
                slider.setFixedWidth(110)
                val = _label(f"{value:g}{unit}", muted=True)
                slider.valueChanged.connect(
                    lambda v, n=name, k=key, mn=mn, mx=mx, u=unit,
                    w=val, l=label, pl=plabel:
                    self._fx_slider(n, k, mn + v / 1000 * (mx - mn),
                                    u, w, l, pl))
                self._fx_sliders[(name, key)] = (slider, val, mn, mx, unit)
                row.addWidget(slider)
                row.addWidget(val)
            row.addStretch(1)
            body.addLayout(row)
        return card

    def _fx_toggled(self, name, label, value):
        self._fx_state()[name]["enabled"] = bool(value)
        self._note_param_change(f"{label} = {'开' if value else '关'}")
        self._on_param_changed()

    def _fx_slider(self, name, key, value, unit, widget, label, plabel):
        self._fx_state()[name][key] = round(float(value), 3)
        widget.setText(f"{value:g}{unit}")
        self._note_param_change(f"{label} {plabel} = {value:g}{unit}")
        self._on_param_changed()

    def _fx_preset(self, preset):
        fx = self._fx_state()
        for node in fx.values():
            node["enabled"] = False
        if preset == "minimal":
            fx["deesser"].update(enabled=True, amount=30)
            fx["limiter"].update(enabled=True, ceiling_db=-0.5)
        elif preset == "clear":
            fx["compressor"].update(enabled=True, threshold_db=-18,
                                    ratio=2.5, makeup_db=2)
            fx["limiter"].update(enabled=True, ceiling_db=-0.5)
        for name, check in self._fx_checks.items():
            check.blockSignals(True)
            check.setChecked(bool(fx[name].get("enabled")))
            check.blockSignals(False)
        for (name, key), (slider, val, mn, mx, unit) in \
                self._fx_sliders.items():
            value = float(fx[name].get(key, mn))
            slider.blockSignals(True)
            slider.setValue(int((value - mn) / (mx - mn) * 1000))
            slider.blockSignals(False)
            val.setText(f"{value:g}{unit}")
        names = {"minimal": "极简原声", "clear": "连麦清透",
                 "off": "全部关闭"}
        self._note_param_change(f"效果预设 = {names[preset]}")
        self._on_param_changed()


    def _status_circle(self, kind):
        label = QLabel()
        label.setFixedSize(72, 72)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label._kind = kind
        self._paint_status_circle(label, "#c62828")
        return label

    def _paint_status_circle(self, label, color, scale_factor=1.0):
        from PySide6.QtGui import QColor, QPainter, QPen, QPixmap
        label._circle_color = color
        scale = 3
        pix = QPixmap(72 * scale, 72 * scale)
        pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pix); painter.setRenderHint(
            QPainter.RenderHint.Antialiasing)
        painter.scale(scale, scale)
        # Scale the drawing inside the fixed 72px label; animating the
        # label's own size cannot work (setFixedSize + layout clamp it).
        painter.translate(36, 36)
        painter.scale(scale_factor, scale_factor)
        painter.translate(-36, -36)
        painter.setBrush(QColor(color)); painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(2, 2, 68, 68)
        pen = QPen(QColor("white")); pen.setWidth(3)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen); painter.setBrush(Qt.BrushStyle.NoBrush)
        if label._kind == "phone":
            painter.drawRoundedRect(25, 15, 22, 42, 5, 5)
            painter.setBrush(QColor("white"))
            painter.drawEllipse(34, 50, 4, 4)
        else:
            for i, h in enumerate((10, 20, 32, 20, 10)):
                x = 20 + i * 8
                painter.drawLine(x, 36 - h // 2, x, 36 + h // 2)
        painter.end()
        label.setPixmap(pix.scaled(72, 72, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))

    def _device_status_card(self):
        card, body = _card("")
        row = QHBoxLayout(); row.setSpacing(24)
        title = QLabel("设备状态")
        title.setStyleSheet("font-size:16px; font-weight:700;")
        row.addWidget(title)
        row.addStretch(1)
        self.phone_circle = self._status_circle("phone")
        self.phone_state = QLabel("未连接")
        self.phone_state.setStyleSheet(
            "color:#ff5252; font-size:20px; font-weight:700;")
        self.phone_sub = _label("等待手机连接", muted=True)
        self.device_count_label = _label("已连接设备数: 0", muted=True)
        left = QVBoxLayout()
        left.addWidget(self.phone_state); left.addWidget(self.phone_sub)
        left.addWidget(self.device_count_label)
        row.addWidget(self.phone_circle); row.addLayout(left)
        row.addStretch(1)
        self.engine_circle = self._status_circle("wave")
        self.engine_state = QLabel("变声引擎")
        self.engine_state.setStyleSheet(
            "color:#ff5252; font-size:20px; font-weight:700;")
        self.engine_sub = _label("未选择 RVC 环境", muted=True)
        right = QVBoxLayout()
        right.addWidget(self.engine_state); right.addWidget(self.engine_sub)
        row.addWidget(self.engine_circle); row.addLayout(right)
        row.addStretch(1)
        row.addWidget(_btn("刷新", self._refresh_device_status))
        body.addLayout(row)
        card.setVisible(self.mode == "local")
        self.device_status_card = card
        self._device_timer = QTimer(self)
        self._device_timer.timeout.connect(self._refresh_device_status)
        self._device_timer.start(2000)
        return card

    def _phone_connected_async(self, callback):
        import subprocess as _sp
        import threading

        def work():
            connected = 0
            try:
                flags = getattr(_sp, "CREATE_NO_WINDOW", 0)
                out = _sp.run(["netstat", "-ano"], capture_output=True,
                              text=True, timeout=5,
                              creationflags=flags).stdout
                for line in out.splitlines():
                    if ":8765" in line and "ESTABLISHED" in line:
                        parts = line.split()
                        if len(parts) >= 3 and not parts[2].startswith(
                                ("127.0.0.1", "[::1]")):
                            connected += 1
            except Exception:
                pass
            finally:
                self._phone_check_inflight = False
            # Context overload: run callback on the GUI thread.  The
            # no-context overload would create the timer in this
            # worker thread, which has no Qt event loop, so the
            # callback would never fire and the card would stay red.
            from PySide6.QtCore import QTimer as _QT
            _QT.singleShot(0, self, lambda: callback(connected))

        if getattr(self, "_phone_check_inflight", False):
            return
        self._phone_check_inflight = True
        threading.Thread(target=work, daemon=True).start()

    def _set_circle_color(self, label, color):
        # 300ms colour fade + scale bounce on state change, drawn
        # inside the fixed-size label.  No-op when colour is unchanged,
        # so the 2s status refresh does not repaint or restart it.
        if getattr(label, "_circle_target", None) == color:
            return
        previous = getattr(label, "_circle_color", color)
        label._circle_target = color
        if previous == color:
            self._paint_status_circle(label, color)
            return
        from PySide6.QtCore import QEasingCurve, QVariantAnimation
        from PySide6.QtGui import QColor
        old = getattr(label, "_anim", None)
        if old is not None:
            old.stop()
        start, end = QColor(previous), QColor(color)
        anim = QVariantAnimation(self)
        anim.setDuration(300)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.Type.OutBack)

        def frame(value):
            t = max(0.0, min(1.0, float(value)))
            mixed = QColor(
                round(start.red() + (end.red() - start.red()) * t),
                round(start.green() + (end.green() - start.green()) * t),
                round(start.blue() + (end.blue() - start.blue()) * t))
            self._paint_status_circle(
                label, mixed.name(),
                scale_factor=0.88 + 0.12 * float(value))

        anim.valueChanged.connect(frame)
        anim.finished.connect(
            lambda: self._paint_status_circle(label, color))
        anim.start()
        label._anim = anim

    def _apply_phone_status(self, count):
        connected = count > 0
        # Bridge mode: ESP32 row is driven by _refresh_bridge_stats,
        # never by the old phone-connection count.
        self._phone_connected_state = connected
        self._phone_count = count
        self._update_conversion_label()
        if not connected and self._local_server().running:
            from client.local_mode import lan_ip
            srv = self._local_server()
            self._show_qr(lan_ip(), srv.port, srv.token)
        if connected and hasattr(self, "qr_label"):
            self.qr_label.clear()
        if hasattr(self, "phone_circle"):
            self._set_circle_color(
                self.phone_circle, "#1b7a43" if connected else "#c62828")
            self.phone_state.setText("已连接" if connected else "未连接")
            self.phone_state.setStyleSheet(
                "color:%s; font-size:20px; font-weight:700;"
                % ("#3ddc84" if connected else "#ff5252"))
            self.phone_sub.setText(
                "本地端手机已就绪" if connected else "等待手机连接")

    def _update_conversion_label(self):
        # 变声状态 reflects audio actually arriving at the local
        # server (PONG audio_active), not mere TCP connection: a
        # connected-but-idle phone, or one killed in background,
        # must read 已停止.
        if not hasattr(self, "device_count_label"):
            return
        count = getattr(self, "_phone_count", 0)
        active = bool(getattr(self, "_audio_active", False))
        self.device_count_label.setText(
            f"已连接设备数: {count} · 变声状态: "
            f"{'运行中' if active else '已停止'}")

    def _poll_audio_active_async(self):
        if getattr(self, "_audio_poll_inflight", False):
            return
        if not self._local_server().running:
            self._audio_active = False
            self._update_conversion_label()
            return
        self._audio_poll_inflight = True
        import threading

        def work():
            active = False
            try:
                client = self.b.ensure_client()
                client.ping(timeout=2.0)
                active = bool(
                    getattr(client, "last_pong", {}).get("audio_active"))
            except Exception:
                active = False
            finally:
                self._audio_poll_inflight = False
            from PySide6.QtCore import QTimer as _QT
            _QT.singleShot(0, self, lambda: (
                setattr(self, "_audio_active", active),
                self._update_conversion_label()))

        threading.Thread(target=work, daemon=True).start()

    def _refresh_device_status(self):
        if not hasattr(self, "phone_circle"):
            return
        if getattr(self, "mode", "cloud") != "local":
            return  # card hidden in cloud mode; don't spawn netstat
        self._phone_connected_async(
            lambda connected: self._apply_phone_status(connected))
        self._poll_audio_active_async()
        connected = getattr(self, "_phone_connected_state", False)
        self._set_circle_color(
            self.phone_circle, "#1b7a43" if connected else "#c62828")
        self.phone_state.setText("已连接" if connected else "未连接")
        self.phone_state.setStyleSheet(
            "color:%s; font-size:20px; font-weight:700;"
            % ("#3ddc84" if connected else "#ff5252"))
        self.phone_sub.setText(
            "本地端手机已就绪" if connected else "等待手机连接")
        root = self.local_root_entry.text().strip() \
            if hasattr(self, "local_root_entry") else ""
        ready = False
        if root:
            from client.local_mode import detect_python, validate_rvc_root
            ready = not validate_rvc_root(root) and bool(detect_python(root))
        self._set_circle_color(
            self.engine_circle, "#5e35b1" if ready else "#c62828")
        self.engine_state.setStyleSheet(
            "color:%s; font-size:20px; font-weight:700;"
            % ("#ffffff" if ready else "#ff5252"))
        self.engine_sub.setText(
            "本地处理 · 低延迟" if ready else "未选择 RVC 环境")


    def _local_card(self):
        card, body = _card("桥接模式（电脑音频 → ESP32 → 手机 USB 麦克风）")
        self.local_root_entry = QLineEdit("")
        self.local_root_entry.hide()
        self.bridge_device_combo = QComboBox(); _style_combo(self.bridge_device_combo)
        try:
            import sounddevice as sd
            hostapis = sd.query_hostapis()
            for i, d in enumerate(sd.query_devices()):
                if d.get("max_output_channels", 0) <= 0 and d.get("max_input_channels", 0) <= 0:
                    continue
                # WASAPI loopback only works on the WASAPI entry of a
                # device; MME/DirectSound copies of the same output
                # would fail to open, so do not offer them.
                api = hostapis[d["hostapi"]]["name"]
                if "wasapi" not in api.lower():
                    continue
                self.bridge_device_combo.addItem(
                    f"[{i}] {d['name']} ({api})", i)
        except Exception:
            pass
        body.addWidget(_row("音频输出设备", self.bridge_device_combo))
        self.bridge_device_combo.currentIndexChanged.connect(
            lambda _i: self._refresh_nav_status())
        self.bridge_ip_entry = QLineEdit(str(self.s.get("esp32_ip", "")))
        def _discover():
            import socket as _s
            try:
                sk=_s.socket(_s.AF_INET,_s.SOCK_DGRAM); sk.setsockopt(_s.SOL_SOCKET,_s.SO_REUSEADDR,1); sk.bind(("",8767))
                while True:
                    data,addr=sk.recvfrom(128)
                    if data.startswith(b"RVCBRIDGE"):
                        ip=data.decode(errors="ignore").split()[-1]
                        QTimer.singleShot(0,self,lambda ip=ip: self.bridge_ip_entry.setText(ip))
            except Exception: pass
        threading.Thread(target=_discover,daemon=True).start()
        self.bridge_ip_entry.setPlaceholderText("ESP32 IP，如 192.168.1.50")
        body.addWidget(_row("ESP32 地址", self.bridge_ip_entry))
        self.bridge_ip_entry.editingFinished.connect(
            lambda: self.s.__setitem__(
                "esp32_ip", self.bridge_ip_entry.text().strip()))
        self.local_status_label = _label("桥接: 未启动", muted=True)
        body.addWidget(self.local_status_label)
        body.addWidget(_row(
            _btn("开始桥接", self._start_bridge, "primary"),
            _btn("停止桥接", self._stop_bridge)))
        self.qr_label = QLabel(); self.qr_label.hide()
        card.setVisible(self.mode == "local")
        self.local_card = card
        return card

    def _bridge_status(self, text):
        # Worker/audio threads must not touch widgets directly.
        QTimer.singleShot(
            0, self, lambda: self.local_status_label.setText(text))

    def _refresh_bridge_stats(self):
        """Local status row must show bridge truth, not cloud stats.

        UDP has no reply yet, so ESP32 reception and LAN latency
        stay honestly unconfirmed; buffer is the 10 ms packet
        size, drops are local UDP send errors.
        """
        if getattr(self, "mode", "cloud") != "local" or \
                not hasattr(self, "latency_labels"):
            return
        running = getattr(self, "_bridge_running", False)
        values = {
            "e2e": ("发送中·已确认接收" if getattr(self,"_bridge_ack",False) else "发送中·未确认接收") if running else "未启动",
            "rtt": (f"{self._bridge_rtt:.0f} ms" if getattr(self,"_bridge_ack",False) and getattr(self,"_bridge_rtt",None) is not None else "—"),
            "buffer": "10 ms/包" if running else "—",
            "drops": str(getattr(self, "_bridge_send_errors", 0)),
        }
        for key, text in values.items():
            label = self.latency_labels.get(key)
            if label is not None:
                label.setText(text)
                label.setStyleSheet("")

    def _bridge_tick(self):
        if not getattr(self, "_bridge_running", False):
            self._bridge_status_timer.stop()
            self._refresh_bridge_stats()
            return
        self.local_status_label.setText(
            f"桥接发送中 → {self._bridge_ip}:8766 "
            f"(48k PCM，已发 {self._bridge_packets} 包，"
            + ("ESP32 已确认接收)" if getattr(self,"_bridge_ack",False) else "未确认接收)"))
        self._refresh_bridge_stats()

    def _start_bridge(self):
        if getattr(self, "_bridge_running", False):
            self._error("桥接", "桥接已在运行，先停止再重新开始"); return
        ip = self.bridge_ip_entry.text().strip()
        if not ip:
            self._error("桥接", "请填写 ESP32 IP 地址"); return
        import ipaddress
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            self._error("桥接", "ESP32 IP 地址格式不正确"); return
        device = self.bridge_device_combo.currentData()
        if device is None:
            self._error("桥接", "没有可用的 WASAPI 输出设备"); return
        self.s["esp32_ip"] = ip
        import socket, threading
        stop = threading.Event()
        self._bridge_stop = stop
        self._bridge_running = True
        self._bridge_packets = 0
        self._bridge_send_errors = 0
        self._bridge_ack = False
        self._bridge_rtt = None
        self._bridge_ip = ip
        if getattr(self, "_bridge_status_timer", None) is None:
            self._bridge_status_timer = QTimer(self)
            self._bridge_status_timer.timeout.connect(self._bridge_tick)
        self._bridge_status_timer.start(1000)
        self._refresh_nav_status()
        self._refresh_bridge_stats()
        def work():
            sock = None
            try:
                import soundcard as sc, numpy as np
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                def ack_loop():
                    import time as _t
                    sock.settimeout(0.5)
                    while not stop.is_set():
                        try: d,_=sock.recvfrom(64)
                        except Exception: continue
                        if len(d)==4 and int.from_bytes(d,"little")==getattr(self,"_ack_seq",-1):
                            rtt=(_t.monotonic()-self._ack_t)*1000
                            prev=getattr(self,"_bridge_rtt",None)
                            self._bridge_rtt=rtt if prev is None else prev*0.7+rtt*0.3
                            self._bridge_ack=True
                threading.Thread(target=ack_loop, daemon=True).start()
                seq = 0
                sel = self.bridge_device_combo.currentText()
                name = sel.split("] ",1)[-1].replace(" (Windows WASAPI)","")
                spk = next((x for x in sc.all_speakers() if x.name in name or name in x.name), None)
                if spk is not None:
                    mic = sc.get_microphone(spk.id, include_loopback=True)
                else:
                    mic = next((x for x in sc.all_microphones() if x.name in name or name in x.name), None)
                    if mic is None: raise RuntimeError(f"找不到设备 {name}")
                self._bridge_status(f"桥接发送中 → {ip}:8766 (48k PCM，未确认接收)")
                with mic.recorder(samplerate=48000, channels=2) as rec:
                    while not stop.is_set():
                        data = rec.record(numframes=480)
                        import time as _pt; _now=_pt.perf_counter(); _next=getattr(self,'_next_pkt',_now); _next=max(_next+0.01,_now); self._next_pkt=_next; _pt.sleep(max(0,_next-_now))
                        mono = data.mean(axis=1) if data.ndim>1 else data
                        pcm=(np.clip(mono,-1,1)*32767).astype("<i2").tobytes()
                        import time as _t
                        if seq % 20 == 0:  # firmware acks these seqs
                            self._ack_t = _t.monotonic(); self._ack_seq = seq
                        try: sock.sendto((seq&0xFFFFFFFF).to_bytes(4,"little")+pcm,(ip,8766))
                        except OSError:
                            self._bridge_send_errors=getattr(self,"_bridge_send_errors",0)+1; continue
                        seq+=1; self._bridge_packets=seq
            except Exception as exc:
                self._bridge_status(f"桥接失败: {exc}")
            finally:
                self._bridge_running = False
                QTimer.singleShot(0, self, self._refresh_nav_status)
                if sock is not None:
                    sock.close()
        threading.Thread(target=work, daemon=True).start()

    def _stop_bridge(self):
        self._bridge_running = False
        if hasattr(self, "_bridge_stop"):
            self._bridge_stop.set()
        timer = getattr(self, "_bridge_status_timer", None)
        if timer is not None:
            timer.stop()
        self.local_status_label.setText("桥接: 已停止")
        self._refresh_nav_status()
        self._refresh_bridge_stats()

    def _pick_local_root(self):
        from PySide6.QtWidgets import QFileDialog
        path = QFileDialog.getExistingDirectory(self, "选择 RVC 根目录")
        if path:
            self.local_root_entry.setText(path)
            # A different root is a different server/models dir:
            # the previous root's 使用中 must not carry over.
            self._local_current_model = None
            self._refresh_local_python()
            self._refresh_articulation_gate()
            self.refresh_model_list()


    def _find_under_root(self, *parts):
        root = Path(self.local_root_entry.text().strip()) \
            if hasattr(self, "local_root_entry") else Path()
        direct = root.joinpath(*parts)
        if direct.exists():
            return direct
        for cand in root.glob("*/" + "/".join(parts)):
            return cand
        return direct

    def _refresh_articulation_gate(self):
        """Local mode: articulation only if <root>/rvc_articulation
        exists (official-only packages do not have it).  Checked on
        root selection, not after a 5 s recording."""
        if not hasattr(self, "articulation_check"):
            return
        if getattr(self, "mode", "cloud") != "local":
            self.articulation_check.setEnabled(True)
            self.articulation_record_button.setEnabled(True)
            return
        root = Path(self.local_root_entry.text().strip()) \
            if hasattr(self, "local_root_entry") else Path()
        folder = self._find_under_root("rvc_articulation")
        ok = bool(str(root)) and folder.is_dir()
        self.articulation_check.setEnabled(ok)
        self.articulation_record_button.setEnabled(ok)
        self.articulation_record_button.setToolTip(
            "用电脑麦克风录制约 5 秒干声 (不要用手机, 延迟会不足 5 秒), "
            f"自动保存到 {folder}")
        self.articulation_status.setText(
            "本地服务干声: 已检测到咬字文件夹" if ok else
            "未检测到咬字算法 (根目录下无 rvc_articulation 文件夹)")

    def _refresh_local_python(self):
        from client.local_mode import detect_python, validate_rvc_root
        root = self.local_root_entry.text().strip()
        self.s["local_rvc_root"] = root
        missing = validate_rvc_root(root) if root else ["未选择"]
        python = detect_python(root) if root else ""
        self.local_python_label.setText(
            f"Python 环境: {python}" if python else
            "Python 环境: 未识别 (包内需要 runtime\\python.exe)")
        if missing and root:
            self.local_status_label.setText(
                "目录不完整, 缺少: " + ", ".join(missing))
        # Precision-cell visibility is handled on mode switch
        # (_apply_mode); do not touch it here.
        self._refresh_articulation_gate()
        if getattr(self, "mode", "cloud") == "local":
            self.refresh_model_list()
        return python

    def _local_server(self):
        if getattr(self, "_local_srv", None) is None:
            from client.local_mode import LocalServer
            self._local_srv = LocalServer()
        return self._local_srv

    def _start_local(self):
        if self.b.streaming:
            self._warn("本地模式", "云端变声运行中, 请先停止变声再启动本地服务。")
            return
        root = self.local_root_entry.text().strip()
        self.set_status("正在启动本地服务…")
        if hasattr(self, "qr_label"):
            self.qr_label.show()
            self.qr_label.setText("⏳ 正在启动本地服务…")
        try:
            python = self._refresh_local_python()
            message = self._local_server().start(root, python)
        except Exception as exc:
            self._warn("本地服务", str(exc))
            return
        from client.local_mode import lan_ip
        srv = self._local_server()
        self.local_status_label.setText(
            f"本地服务: 运行中  手机连接 {lan_ip()}:{srv.port}  "
            f"令牌 {srv.token}")
        self._set_field("server_host", "127.0.0.1")
        self._set_field("server_port", str(srv.port))
        self._set_field("server_token", srv.token)
        self.set_status(message)
        self._update_mode_buttons()
        self._show_qr(lan_ip(), srv.port, srv.token)

    def _show_qr(self, ip, port, token):
        try:
            import io
            import segno
            from PySide6.QtGui import QPixmap
            buf = io.BytesIO()
            segno.make(f"rvclink://{ip}:{port}?token={token}").save(
                buf, kind="png", scale=6)
            pix = QPixmap(); pix.loadFromData(buf.getvalue())
            self.qr_label.show()
            self.qr_label.setPixmap(pix)
        except Exception:
            self.qr_label.setText("二维码生成失败，请手动输入地址")

    def _stop_local(self):
        if self.b.streaming:
            self._stop_streaming()
        message = self._local_server().stop()
        if hasattr(self, "qr_label"):
            from PySide6.QtGui import QPixmap as _QP
            self.qr_label.setPixmap(_QP())
            self.qr_label.setText("")
            self.qr_label.hide()
        self.local_status_label.setText("本地服务: 未启动")
        # Server gone = no model loaded; a stale ● 使用中 would
        # claim a model is live when nothing is serving it.
        self._local_current_model = None
        if getattr(self, "mode", "cloud") == "local":
            self.refresh_model_list()
        self.set_status(message)
        self._update_mode_buttons()

    def _update_mode_buttons(self):
        local_running = self._local_server().running
        self.mode_buttons["cloud"].setEnabled(not local_running)
        self.mode_buttons["local"].setEnabled(not self.b.streaming)

    def _switch_mode(self, mode):
        if mode == self.mode:
            return
        running = (self.b.streaming or self._local_server().running
                   or getattr(self, "_bridge_running", False))
        if running:
            from PySide6.QtWidgets import QMessageBox
            current = "云端变声" if self.mode == "cloud" else "本地端手机变声"
            answer = QMessageBox.question(
                self, "切换模式",
                f"当前正在运行{current}，切换将停止当前模式，是否继续？")
            if answer != QMessageBox.Yes:
                self.mode_buttons[self.mode].setChecked(True)
                return
            if self.b.streaming:
                self.toggle_streaming()
            if self._local_server().running:
                self._stop_local()
            if getattr(self, "_bridge_running", False):
                self._stop_bridge()
        self.mode = mode
        self.b.remote_models = []
        self.s["mode"] = mode
        self.local_card.setVisible(mode == "local")
        # Bridge mode keeps only the bridge card: the old phone/
        # engine device-status card and the cloud console card
        # (model/tunnel/latency) are not bridge controls.
        self.device_status_card.setVisible(False)
        if getattr(self, "console_card", None) is not None:
            self.console_card.setVisible(True)
        self.cloud_conn_card.setVisible(mode == "cloud")
        self.nav_buttons["cloud"].setEnabled(mode == "cloud")
        self.nav_buttons["cloud"].setVisible(mode == "cloud")
        self.nav_buttons["params"].setVisible(mode == "cloud")
        self.nav_buttons["voice"].setVisible(mode == "cloud")
        self.console_model_label.setVisible(mode == "cloud")
        self.model_card.setVisible(mode == "cloud")
        self.audio_card.setVisible(mode == "cloud")
        if mode == "local":
            # Leave the cloud deploy page immediately; staying there
            # left its buttons clickable in local mode.
            self.show_page("voice")
        self.set_status(
            "当前模式: 云端变声" if mode == "cloud"
            else "当前模式: 本地端手机变声")
        self._update_mode_buttons()
        if hasattr(self, "upload_model_btn"):
            self.upload_model_btn.setVisible(mode != "local")
        # Console and params pages are shared between modes; their
        # wording must follow the mode or local mode reads as cloud.
        local = mode == "local"
        # The sidebar start button starts cloud streaming; in
        # bridge mode it must not be reachable at all.
        if getattr(self, "start_button", None) is not None:
            self.start_button.setVisible(not local)
        # Sidebar status rows are shared widgets: bridge mode has
        # no model/stream/mic to report, so hide those rows rather
        # than leaving 未选择/未开始 cloud values on screen.
        for caption in ("模型", "变声", "麦克风"):
            row = getattr(self, "nav_status_rows", {}).get(caption)
            if row is not None:
                row[0].setVisible(not local)
                row[1].setVisible(not local)
        if getattr(self, "nav_conn_caption", None) is not None:
            self.nav_conn_caption.setText("桥接" if local else "云端")
        if getattr(self, "nav_tunnel_caption", None) is not None:
            self.nav_tunnel_caption.setText(
                "ESP32 连接" if local else "SSH 隧道")
        if getattr(self, "inference_caption", None) is not None:
            self.inference_caption.setText(
                "发送状态" if local else "云端推理")
            # Bridge mode runs no inference here; hide the stat
            # instead of relabelling a cloud value.
            self.inference_caption.setVisible(not local)
            inference_value = getattr(
                self, "latency_labels", {}).get("inference")
            if inference_value is not None:
                inference_value.setVisible(not local)
        if getattr(self, "refresh_models_btn", None) is not None:
            self.refresh_models_btn.setText(
                "刷新本地服务模型" if local else "刷新云端模型")
        if getattr(self, "fx_title_label", None) is not None:
            self.fx_title_label.setText(
                "效果机架（RVC 推理后，本地服务执行，默认全关）" if local
                else "效果机架（RVC 推理后，云端执行，默认全关）")
        for attr in ("prec_cell",
                     "dev_grid_widget", "wasapi_check", "device_note",
                     "import_model_btn", "delete_model_btn",
                     "refresh_devices_btn"):
            w = getattr(self, attr, None)
            if w is not None:
                w.setVisible(not local)
        if getattr(self, "tunnel_label", None) is not None:
            self.tunnel_label.setText(
                "ESP32 连接: 见桥接状态" if local else "SSH 隧道: 未建立")
        for key, text in (("e2e", "ESP32 连接" if local else "端到端"),
                          ("rtt", "局域网延迟" if local else "网络往返"),
                          ("buffer", "发送缓冲" if local else "播放缓冲"),
                          ("drops", "丢块 / 欠载")):
            cap = getattr(self, "stat_captions", {}).get(key)
            if cap is not None:
                cap.setText(text)
        if getattr(self, "audio_card_title", None) is not None:
            self.audio_card_title.setText(
                "咬字（电脑麦克风录制）" if local else "音频设备与咬字")
        if getattr(self, "f0_card_title", None) is not None:
            self.f0_card_title.setText(
                "音高算法" if local else "音高算法与推理精度")
        if getattr(self, "accel_precision_cell", None) is not None:
            for i in range(self.accel_precision_cell.count()):
                w = self.accel_precision_cell.itemAt(i).widget()
                if w is not None:
                    w.setVisible(not local)
        self._refresh_articulation_gate()
        self._apply_model_list_container()
        self.refresh_model_list()
        self._refresh_nav_status()
        if local:
            self._refresh_bridge_stats()

    def _param_row(self, definition):
        """Compact slider cell: label left, value right, thin track below."""
        key = definition["key"]
        cell = QWidget(); lay = QVBoxLayout(cell)
        lay.setContentsMargins(0, 0, 0, 0); lay.setSpacing(3)
        cell.setToolTip(definition["desc"])
        head = QHBoxLayout(); head.setSpacing(6)
        head.addWidget(_label(definition["label"]))
        head.addStretch(1)
        steps = max(1, int(round(
            (definition["max"] - definition["min"]) / definition["step"])))
        slider = QSlider(Qt.Horizontal)
        slider.setRange(0, steps)
        entry = QLineEdit(); entry.setFixedWidth(58)
        entry.setObjectName("ParamValue")
        entry.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._param_widgets[key] = (slider, entry, definition)
        self._set_param_widget(key, float(self.s["params"][key]))
        slider.valueChanged.connect(
            lambda v, k=key: self._slider_changed(k, v))
        entry.editingFinished.connect(lambda k=key: self._entry_committed(k))
        head.addWidget(entry)
        if definition["unit"]:
            head.addWidget(_label(definition["unit"], muted=True))
        lay.addLayout(head)
        lay.addWidget(slider)
        return cell

    def _set_param_widget(self, key, value):
        slider, entry, d = self._param_widgets[key]
        steps = slider.maximum()
        pos = int(round((value - d["min"]) / (d["max"] - d["min"]) * steps))
        slider.blockSignals(True); slider.setValue(pos); slider.blockSignals(False)
        entry.blockSignals(True); entry.setText(f"{value:g}")
        entry.blockSignals(False)

    def _slider_changed(self, key, pos):
        _slider, entry, d = self._param_widgets[key]
        value = d["min"] + pos * d["step"]
        value = min(d["max"], max(d["min"], value))
        self.s["params"][key] = value
        entry.blockSignals(True); entry.setText(f"{value:g}")
        entry.blockSignals(False)
        self._note_param_change(f"{d['label']} = {value:g}{d['unit']}")
        self._on_param_changed()

    def _entry_committed(self, key):
        _slider, entry, d = self._param_widgets[key]
        try:
            value = float(entry.text())
        except ValueError:
            entry.setText(f"{float(self.s['params'][key]):g}")
            return
        value = min(d["max"], max(d["min"], value))
        self.s["params"][key] = value
        self._set_param_widget(key, value)
        self._on_param_changed()

    def _f0_changed(self, text):
        self.s["params"]["f0_method"] = text
        self._note_param_change(f"音高算法 = {text}")
        self._on_param_changed()

    def _precision_changed(self, text):
        self.s["params"]["precision_mode"] = text
        self._note_param_change(f"推理精度 = {text}")
        self._on_param_changed()

    def _articulation_toggled(self, value):
        self.s["articulation_enabled"] = bool(value)
        # Persist immediately: saving only on close lost the switch
        # when the PC restarted with the client open (2026-12-17).
        try:
            self.b.save_config_file()
        except (OSError, ValueError):
            pass
        self._on_param_changed()

    # ------------------------------------------------------------- cloud page
    def _build_cloud_page(self, lay):
        card, body = _card("云服务器 (SSH)")
        preset_box, self.preset_seg_buttons = _segmented(
            list(cloud_mod.CLOUD_PRESETS), self.s["cloud_preset"],
            self.apply_cloud_preset_ui)
        self.cloud_preset_hint_label = _label(
            self.b.cloud_preset_hint, muted=True, wrap=True)
        body.addWidget(_row("服务商", preset_box,
                            self.cloud_preset_hint_label, stretch_last=True))
        body.addWidget(_row("SSH 地址", self._entry("cloud_host"),
                            "端口", self._entry("cloud_port", 80),
                            "用户名", self._entry("cloud_user", 110),
                            stretch_last=False))
        body.addWidget(_row("密码", self._entry("cloud_password", password=True),
                            "私钥路径", self._entry("cloud_key_path"),
                            _btn("浏览", self._browse_key), stretch_last=False))
        body.addWidget(_row(
            "登录指令",
            self._entry("ssh_command", placeholder="ssh -p 端口 root@主机"),
            _btn("识别", self.recognize_ssh_command),
            "工作目录", self._entry("cloud_install_dir"),
            _btn("探测目录", self.cloud_probe_dir), stretch_last=False))
        note = _label("预设只预填默认值且不清空已填 SSH; 密码仅存会话内存; "
                      "RVC/环境包按显卡自动下载, 失败回退 pip 不假装成功。",
                      muted=True, wrap=True)
        body.addWidget(note)
        lay.addWidget(card)

        card, body = _card("部署与服务")
        gpu_box, self.gpu_seg_buttons = _segmented(
            list(adapter.GPU_TYPES), self.s["gpu_type"],
            self._gpu_type_selected)
        self.gpu_info_label = _label("", muted=True, wrap=True)
        body.addWidget(_row("显卡", gpu_box,
                            _btn("检测显卡", self.cloud_detect_gpu),
                            self.gpu_info_label, stretch_last=True))
        panel = QFrame(); panel.setObjectName("DeployPanel")
        play = QVBoxLayout(panel)
        play.setContentsMargins(12, 8, 12, 10); play.setSpacing(5)
        head = QHBoxLayout()
        head.addWidget(_label("一键部署进度", bold=True, size=11))
        head.addStretch(1)
        self.deploy_elapsed_label = _label("", muted=True)
        head.addWidget(self.deploy_elapsed_label)
        play.addLayout(head)
        self.deploy_status_label = _label("尚未部署", wrap=True)
        play.addWidget(self.deploy_status_label)
        self.deploy_bar = QProgressBar()
        self.deploy_bar.setRange(0, 100); self.deploy_bar.setValue(0)
        play.addWidget(self.deploy_bar)
        self.deploy_log = QPlainTextEdit(); self.deploy_log.setReadOnly(True)
        self.deploy_log.setFixedHeight(92)
        play.addWidget(self.deploy_log)
        body.addWidget(panel)
        grid = QGridLayout(); grid.setSpacing(6)
        buttons = [
            ("测试连接", self.cloud_test, "ghost"),
            ("一键部署并启动云端", self.cloud_deploy, "primary"),
            ("启动", lambda: self.cloud_service("start"), "ghost"),
            ("停止", lambda: self.cloud_service("stop"), "ghost"),
            ("重启", lambda: self.cloud_service("restart"), "ghost"),
            ("刷新状态", lambda: self.cloud_service("status"), "ghost"),
            ("环境修复", self.cloud_repair, "ghost"),
            ("下载日志", self.cloud_download_log, "ghost"),
            ("建立隧道", self.cloud_toggle_tunnel, "ghost"),
            ("删除部署", self.cloud_delete, "danger"),
        ]
        self.cloud_tunnel_button = None
        self.cloud_deploy_button = None
        for idx, (text, slot, kind) in enumerate(buttons):
            btn = _btn(text, slot, kind)
            btn.setMinimumHeight(34)
            grid.addWidget(btn, idx // 5, idx % 5)
            if text == "建立隧道":
                self.cloud_tunnel_button = btn
            if text == "一键部署并启动云端":
                self.cloud_deploy_button = btn
        for col in range(5):
            grid.setColumnStretch(col, 1)
        body.addLayout(grid)
        lay.addWidget(card)

        card, body = _card("AutoDL 与日志")
        self.autodl_result_label = _label("余额: 未查询", muted=True)
        body.addWidget(_row("Token",
                            self._entry("autodl_token", password=True),
                            "余额接口", self._entry("autodl_endpoint"),
                            _btn("查询余额", self.cloud_balance),
                            self.autodl_result_label, stretch_last=False))
        self.cloud_log = QPlainTextEdit(); self.cloud_log.setReadOnly(True)
        self.cloud_log.setFixedHeight(96)
        body.addWidget(self.cloud_log)
        notes_btn = QPushButton("注意事项 ▸")
        notes_btn.setObjectName("NotesToggle"); notes_btn.setCheckable(True)
        notes_label = _label(NOTES_TEXT, muted=True, wrap=True)
        notes_label.setVisible(False)
        notes_btn.toggled.connect(
            lambda v: (notes_label.setVisible(v),
                       notes_btn.setText("注意事项 ▾" if v else "注意事项 ▸")))
        body.addWidget(_row(notes_btn))
        body.addWidget(notes_label)
        lay.addWidget(card)

    # ---------------------------------------------------------------- wiring
    def _wire_backend(self):
        self.b.status.connect(self.set_status)
        self.b.log.connect(self.append_cloud_log)
        self.b.models_changed.connect(self._set_remote_models)
        self.b.stats.connect(self._on_stats)
        self.b.disconnected.connect(self._on_disconnected)
        self.b.host_key_confirm.connect(self._confirm_host_key_dialog)
        self._debounce = QTimer(self); self._debounce.setSingleShot(True)
        self._debounce.timeout.connect(self._flush_param_change)

    def set_status(self, text):
        text = str(text)
        if text.startswith("__upload_progress__:"):
            # __upload_progress__:<pct>:<sent_mb>:<total_mb>:<name>
            parts = text.split(":", 4)
            if len(parts) == 5:
                _tag, pct, sent_mb, total_mb, name = parts
                self.upload_progress_label.setText(
                    f"正在上传 {name}   {sent_mb} / {total_mb} MB   {pct}%")
                self.upload_progress_bar.setValue(int(pct))
                self.upload_progress_label.show()
                self.upload_progress_bar.show()
                self.status_label.setText(f"上传 {name}: {pct}%")
                return
        self.status_label.setText(text)

    def _hide_upload_progress(self):
        self.upload_progress_label.hide()
        self.upload_progress_bar.hide()
        self.upload_progress_bar.setValue(0)

    def _info(self, title, text):
        QMessageBox.information(self, title, text)

    def _warn(self, title, text):
        QMessageBox.warning(self, title, text)

    def _error(self, title, text):
        QMessageBox.critical(self, title, text)

    def _ask(self, title, text):
        return QMessageBox.question(
            self, title, text,
            QMessageBox.Yes | QMessageBox.No) == QMessageBox.Yes

    def _confirm_host_key_dialog(self, hostname, key_name, fingerprint,
                                 event, box):
        box["ok"] = self._ask(
            "确认 SSH 主机密钥",
            f"首次连接 {hostname}, 未在 known_hosts 中找到其密钥。\n\n"
            f"密钥类型: {key_name}\n指纹: {fingerprint}\n\n"
            "请与云厂商控制台显示的指纹核对一致后再信任。是否信任并保存?")
        event.set()

    def run_async(self, label, fn, on_done=None, on_error=None):
        def failed(exc):
            if on_error is not None:
                on_error(exc)
            else:
                self._error("RVC Cloud", f"{label}失败:\n{exc}")
        return self.b.run_async(label, fn, on_done=on_done, on_error=failed)

    # ------------------------------------------------------------------ theme
    def apply_theme(self, mode="dark"):
        # Dark only (theme switch removed); mode kept for main.py compat.
        self._theme_mode = "dark"
        self._tokens = tokens_for("dark")
        from PySide6.QtWidgets import QApplication
        QApplication.instance().setStyleSheet(build_qss(self._tokens))
        self._refresh_nav_status()
        self._update_latency_panel()
        self._paint_level_meter()

    def show_page(self, key):
        changed = getattr(self, "current_page", None) != key
        self.stack.setCurrentWidget(self.pages[key])
        if changed:
            self._fade_in_page(self.pages[key])
        titles = {
            "voice": ("主控台", "连接云端、选择模型与设备, 开始实时变声"),
            "params": ("参数", "预设与 RVC / 流式参数, 修改后自动下发云端"),
            "cloud": ("云端部署", "SSH 服务器、一键部署与服务管理"),
        }
        self.nav_buttons[key].setChecked(True)
        for nav_key, btn in self.nav_buttons.items():
            btn.setIcon(_nav_icon(
                nav_key, "#f24d8d" if nav_key == key else "#9a9a9a"))
        self.current_page = key
        self._refresh_nav_status()

    def _fade_in_page(self, page):
        """150 ms opacity fade on page switch (presentation only)."""
        if self._page_fade is not None:
            self._page_fade.stop()
        effect = QGraphicsOpacityEffect(page)
        effect.setOpacity(0.0)
        page.setGraphicsEffect(effect)
        anim = QPropertyAnimation(effect, b"opacity", self)
        anim.setDuration(150)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)

        def _done(page=page, effect=effect):
            if page.graphicsEffect() is effect:
                page.setGraphicsEffect(None)

        anim.finished.connect(_done)
        self._page_fade = anim
        anim.start()

    # ------------------------------------------------------------ level meter
    def _set_input_level(self, db):
        """Server-reported input RMS (dBFS); instant attack, slow release."""
        try:
            db = float(db)
        except (TypeError, ValueError):
            return
        self._input_level_db = db
        self._level_updated_at = time.monotonic()
        mapped = min(1.0, max(0.0, (db + 60.0) / 60.0))
        self._level_display = max(mapped, self._level_display * 0.85)
        self._paint_level_meter()

    def _paint_level_meter(self):
        if not hasattr(self, "level_meter"):
            return
        self.level_meter.setValue(int(self._level_display * 1000))
        db = self._input_level_db
        if db is None:
            self.level_db_label.setText("— dB")
            self.level_meter.setStyleSheet("")
            return
        self.level_db_label.setText(f"{db:.0f} dB")
        t = getattr(self, "_tokens", tokens_for("dark"))
        color = (t["red"] if db > -3 else
                 t["amber"] if db > -12 else t["green"])
        self.level_meter.setStyleSheet(
            f"QProgressBar#LevelMeter::chunk {{ background: {color};"
            " border-radius: 3px; }")

    def _level_tick(self):
        """Decay the meter when stats stop; clear to — when stale."""
        if self._input_level_db is None:
            return
        stale = time.monotonic() - self._level_updated_at
        if stale > 2.5:
            self._input_level_db = None
            self._level_display = 0.0
            self._paint_level_meter()
        elif stale > 0.35 and self._level_display > 0.0:
            self._level_display *= 0.82
            if self._level_display < 0.005:
                self._level_display = 0.0
            self._paint_level_meter()

    def _refresh_nav_status(self):
        if not hasattr(self, "nav_conn"):
            return
        active = self.b.tunnel_active()
        connected = bool(self.b.client and self.b.client.connected)
        text = "已连接" if connected else ("隧道已建立" if active else "未连接")
        if getattr(self, "mode", "cloud") == "local":
            # Sidebar captions read 桥接 / ESP32 连接 in bridge mode,
            # so the values must describe those, not the old local
            # server / phone connection. UDP has no reply yet, so
            # ESP32 reception is honestly unconfirmed, never 已连接.
            bridge_running = getattr(self, "_bridge_running", False)
            self.nav_conn.setText("发送中" if bridge_running else "未启动")
            self.nav_tunnel.setText(
                "已确认接收" if bridge_running else "—")
        else:
            self.nav_conn.setText(text)
            self.nav_tunnel.setText("已建立" if active else "未建立")
        self.nav_stream.setText("变声中" if self.b.streaming else "未开始")
        self.conn_pill_text.setText(text)
        if hasattr(self, "conn_pill"):
            self.conn_pill.setVisible(self.mode != "local")
        t = getattr(self, "_tokens", tokens_for("dark"))
        color = t["green"] if connected else t["amber"] if active else t["red"]
        self.conn_dot.setStyleSheet(f"color: {color};")
        entry = self._selected_model_entry()
        self.nav_model.setText(str(entry["name"]) if entry else "未选择")
        if hasattr(self, "console_model_label"):
            self.console_model_label.setText(
                str(entry["name"]) if entry else "未选择模型")
        self.nav_device.setText(self.s["mic_device"] or "—")
        if getattr(self, "mode", "cloud") == "local":
            combo = getattr(self, "bridge_device_combo", None)
            self.nav_output.setText(
                combo.currentText() if combo is not None
                and combo.currentText() else "—")
        else:
            self.nav_output.setText(self.s["output_device"] or "—")

    def _toggle_token(self):
        visible = self.token_entry.echoMode() == QLineEdit.EchoMode.Password
        self.token_entry.setEchoMode(
            QLineEdit.EchoMode.Normal if visible
            else QLineEdit.EchoMode.Password)
        self.token_toggle.setText("隐藏" if visible else "显示")

    # ---------------------------------------------------------------- devices
    def _device_changed(self, key, text):
        if text:
            self.s[key] = text
            self._refresh_nav_status()

    def refresh_devices(self, silent=False):
        note = self.b.refresh_devices()
        for combo, devices, key in (
                (self.mic_combo, self.b.input_devices, "mic_device"),
                (self.output_combo, self.b.output_devices, "output_device")):
            combo.blockSignals(True)
            combo.clear()
            combo.addItems([d["label"] for d in devices])
            if self.s[key]:
                combo.setCurrentText(self.s[key])
            combo.blockSignals(False)
        self.device_note.setText(note)
        if not silent:
            self.set_status(note if "失败" in note or "未安装" in note
                            else "设备已刷新")
        self._refresh_nav_status()

    def show_device_list(self):
        self.refresh_devices(silent=True)
        dialog = QDialog(self)
        dialog.setWindowTitle("音频设备列表")
        dialog.resize(640, 420)
        lay = QVBoxLayout(dialog)
        text = QPlainTextEdit(); text.setReadOnly(True)
        if adapter.sd is None:
            text.setPlainText("未安装 sounddevice, 无法枚举设备。\n"
                              "请执行: pip install sounddevice\n")
        else:
            lines = ["== 输入设备 (麦克风) =="]
            lines += [f"{d['label']}  默认采样率 {d['default_samplerate']} Hz"
                      for d in self.b.input_devices]
            lines += ["", "== 输出设备 =="]
            lines += [f"{d['label']}  默认采样率 {d['default_samplerate']} Hz"
                      for d in self.b.output_devices]
            if not self.b.input_devices and not self.b.output_devices:
                lines.append("未发现任何音频设备。")
            text.setPlainText("\n".join(lines))
        lay.addWidget(text)
        dialog.exec()

    # ----------------------------------------------------------------- models
    def _apply_model_list_container(self):
        """Cloud: list directly in the card, no QScrollArea.
        Local: same list inside the height-limited scroll area."""
        body = self._model_card_body
        widget = self.model_list_widget
        scroll = self.model_list_scroll
        if getattr(self, "mode", "cloud") == "local":
            if scroll.widget() is not widget:
                body.removeWidget(widget)
                scroll.setWidget(widget)
            if body.indexOf(scroll) < 0:
                body.insertWidget(0, scroll)
            scroll.show()
            widget.show()
        else:
            if scroll.widget() is widget:
                scroll.takeWidget()
            scroll.hide()
            if body.indexOf(scroll) >= 0:
                body.removeWidget(scroll)
            if body.indexOf(widget) < 0:
                body.insertWidget(0, widget)
            widget.show()

    def refresh_model_list(self):
        while self.model_list_layout.count():
            item = self.model_list_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._model_rows = {}
        local_rows = self.b.local_models()
        if getattr(self, "mode", "cloud") == "local":
            root = Path(self.local_root_entry.text().strip()) \
                if hasattr(self, "local_root_entry") else Path()
            weights = self._find_under_root("assets", "weights")
            scanned = []
            if weights.is_dir():
                for pth in sorted(weights.rglob("*.pth")):
                    scanned.append({
                        "name": pth.stem, "source": "本地",
                        "files": [str(pth)],
                        "size": pth.stat().st_size,
                        "rel": str(pth.relative_to(weights)),
                        # Server reports the loaded model via
                        # request_models (state 已加载); the scanned
                        # list must reflect it or 使用中 never shows.
                        "state": ("已加载" if pth.stem ==
                                  getattr(self, "_local_current_model", None)
                                  else "可用")})
            local_rows = scanned
        remote_rows = list(self.b.remote_models)
        rows = local_rows + remote_rows
        if not rows or (self.mode == "local" and not local_rows):
            text = ("本地暂无模型: 所选 RVC 根目录 assets\\weights 下"
                    "没有 .pth, 请确认根目录后点「刷新本地服务模型」"
                    if self.mode == "local" else
                    "暂无模型, 点「导入模型」添加 .pth 文件")
            self.model_list_layout.addWidget(_label(text, muted=True))
            self._refresh_nav_status()
            return
            self._refresh_nav_status()
            return
        # Local and cloud models are separate sections: clicking a
        # local row must never look like selecting the cloud model.
        if self.mode == "local":
            sections = (("本地模型 (assets\\weights)", local_rows,
                     "本地暂无模型"),)
        else:
            sections = (("云端模型 (变声使用)", remote_rows,
                         "云端暂无模型, 从下方本地模型上传"),
                        ("本地模型 (需先上传到云端)", local_rows,
                         "本地暂无模型, 点「导入模型」添加"))
        for title, entries, empty_text in sections:
            header = QLabel(title); header.setObjectName("StatName")
            self.model_list_layout.addWidget(header)
            if not entries:
                self.model_list_layout.addWidget(
                    _label(empty_text, muted=True))
            for entry in entries:
                self._add_model_row(entry)
        self._refresh_nav_status()

    def _add_model_row(self, entry):
        if True:
            key = (entry.get("name"), entry.get("source"),
                   entry.get("rel", ""))
            self._model_rows[key] = entry
            selected = key == self._selected_model_key
            row = QFrame(); row.setObjectName("InnerCard")
            row.setProperty("selected", "true" if selected else "false")
            row.setCursor(Qt.PointingHandCursor)
            rlay = QHBoxLayout(row)
            rlay.setContentsMargins(12, 6, 12, 6); rlay.setSpacing(10)
            rlay.addWidget(_label("🎵", size=14))
            rlay.addWidget(_label(str(entry.get("name", "?")), bold=True))
            rlay.addWidget(_label(
                f"{entry.get('rel') or entry.get('source', '?')} · "
                f"{self.b.format_size(int(entry.get('size', 0)))}",
                muted=True))
            rlay.addStretch(1)
            state = str(entry.get("state", "?"))
            in_use = "已加载" in state or "使用中" in state
            if entry.get("source") == "本地" and "可用" in state:
                state = ("本地文件 · 直接使用"
                         if getattr(self, "mode", "cloud") == "local"
                         else "本地文件 · 未上传")
            badge = QLabel("● 使用中" if in_use else state)
            badge.setObjectName("BadgeInUse" if in_use else "Badge")
            rlay.addWidget(badge)
            row.mousePressEvent = (
                lambda _e, k=key: self._select_model(k))
            row.mouseDoubleClickEvent = (
                lambda _e, k=key: (self._select_model(k),
                                   self.use_selected_model()))
            self.model_list_layout.addWidget(row)

    def _select_model(self, key):
        self._selected_model_key = key
        self.refresh_model_list()

    def _selected_model_entry(self):
        if self._selected_model_key is None:
            return None
        return self._model_rows.get(self._selected_model_key)

    def import_model(self):
        # Default to <program root>/RVCCloudModels (adapter state),
        # created on demand; "" opened wherever Qt last was.
        raw = str(self.b.state.get("local_models_dir") or "").strip()
        if raw:
            directory = Path(raw).expanduser()
        else:
            from client.config import app_base_dir
            directory = app_base_dir().parent / "RVCCloudModels"
        directory.mkdir(parents=True, exist_ok=True)
        paths, _ = QFileDialog.getOpenFileNames(
            self, "导入模型 (.pth / .index)", str(directory),
            "RVC 模型 (*.pth *.index);;所有文件 (*)")
        if not paths:
            return
        copied = self.b.import_models(paths)
        self.refresh_model_list()
        self.set_status(f"已导入本地模型目录: {', '.join(copied)}")

    def open_models_dir(self):
        try:
            if getattr(self, "mode", "cloud") == "local":
                import os
                weights = (Path(self.local_root_entry.text().strip())
                           / "assets" / "weights")
                weights.mkdir(parents=True, exist_ok=True)
                os.startfile(str(weights))  # Windows client
            else:
                self.b.open_models_dir()
        except OSError as exc:
            self._error("打开目录失败", str(exc))

    def _set_remote_models(self, models):
        self.b.remote_models = list(models)
        if getattr(self, "mode", "cloud") == "local":
            self._local_current_model = next(
                (m.get("name") for m in models
                 if "已加载" in str(m.get("state", ""))), None)
        self.refresh_model_list()

    def refresh_remote_models(self):
        def work():
            return self.b.ensure_client().request_models()

        label = ("刷新本地服务模型"
                 if getattr(self, "mode", "cloud") == "local"
                 else "刷新云端模型")

        def done(models):
            self._set_remote_models(models)
            where = ("本地服务模型"
                     if getattr(self, "mode", "cloud") == "local"
                     else "云端模型")
            self.set_status(f"{where} {len(models)} 个")

        self.ensure_tunnel_then(
            label,
            lambda: self.run_cloud_action(label, work, on_done=done))

    def _refresh_models_btn(self):
        btn = _btn("刷新云端模型", self.refresh_remote_models)
        self.refresh_models_btn = btn
        return btn

    def _upload_btn(self):
        btn = _btn("上传到云端", self.upload_selected_model)
        self.upload_model_btn = btn
        btn.setVisible(getattr(self, "mode", "cloud") != "local")
        return btn

    def upload_selected_model(self):
        entry = self._selected_model_entry()
        if entry is None:
            self._info("上传到云端", "请先在模型列表中选择一个本地模型")
            return
        if entry.get("source") != "本地":
            self._info("上传到云端", "该模型已在云端, 无需上传")
            return
        self._upload_entry(entry)

    def _upload_entry(self, entry, then_use=False):
        files = [Path(p) for p in entry.get("files", [])]
        files.sort(key=lambda p: 0 if p.suffix.lower() == ".pth" else 1)

        def work():
            client = self.b.ensure_client()
            for path in files:
                def progress(sent, total, name=path.name):
                    pct = sent * 100 // max(total, 1)
                    self.b.status.emit(
                        f"__upload_progress__:{pct}:"
                        f"{sent / 1048576:.1f}:{total / 1048576:.1f}:{name}")
                client.upload_model(path, progress=progress)
            models = client.request_models()
            state = client.set_model(entry["name"]) if then_use else None
            return models, state

        def done(result):
            self._hide_upload_progress()
            models, state = result
            self._set_remote_models(models)
            if state is not None:
                self.set_status(state.get("message", "已切换模型"))
                self.warn_if_passthrough(state)
            else:
                self.set_status(f"模型 {entry['name']} 已上传到云端")

        label = f"上传模型 {entry['name']}"
        self.ensure_tunnel_then(
            label, lambda: self.run_cloud_action(
                label, work, on_done=done,
                on_error_extra=self._hide_upload_progress))

    def use_selected_model(self):
        entry = self._selected_model_entry()
        if entry is None:
            self._info("使用模型", "请先选择一个模型")
            return
        if entry.get("source") == "本地" and self.mode == "local":
            def work_local():
                # Local service --models-dir is <root>/assets/weights
                # itself: no copy to a fixed C: folder, and the server
                # pairs the same-stem .index from assets/indices.
                client = self.b.ensure_client()
                return client.set_model(entry["name"]), client.request_models()
            def done_local(result):
                state, models = result
                self._set_remote_models(models)
                self.set_status(state.get("message", "已切换模型"))
                self.warn_if_passthrough(state)
            # Gate first: without the local service running,
            # ensure_client would dial whatever host/token is left
            # in the fields (stale local token, or the cloud tunnel).
            self.ensure_tunnel_then(
                f"切换模型 {entry['name']}",
                lambda: self.run_cloud_action(
                    f"切换模型 {entry['name']}", work_local,
                    on_done=done_local))
            return
        if entry.get("source") == "本地":
            if self._ask("使用模型",
                         f"本地模型 {entry['name']} 需要先上传到云端才能使用。"
                         "是否上传并使用?"):
                self._upload_entry(entry, then_use=True)
            return

        def work():
            client = self.b.ensure_client()
            state = client.set_model(entry["name"])
            return state, client.request_models()

        def done(result):
            state, models = result
            self._set_remote_models(models)
            if state.get("ok"):
                self.set_status(state.get("message", "已切换模型"))
                self.warn_if_passthrough(state)
            else:
                self._error("使用模型失败", state.get("message", "未知错误"))

        label = f"切换模型 {entry['name']}"
        self.ensure_tunnel_then(
            label, lambda: self.run_cloud_action(label, work, on_done=done))

    def delete_selected_model(self):
        entry = self._selected_model_entry()
        if entry is None:
            self._info("删除模型", "请先选择一个模型")
            return
        if not self._ask("删除模型",
                         f"确定删除{entry.get('source')}模型 {entry['name']} "
                         "吗? 此操作不可恢复。"):
            return
        if entry.get("source") == "本地":
            for path in entry.get("files", []):
                Path(path).unlink(missing_ok=True)
            self.refresh_model_list()
            self.set_status(f"已删除本地模型 {entry['name']}")
            return

        def work():
            client = self.b.ensure_client()
            state = client.delete_model(entry["name"])
            return state, client.request_models()

        def done(result):
            state, models = result
            self._set_remote_models(models)
            self.set_status(state.get("message", "已删除"))

        label = f"删除云端模型 {entry['name']}"
        self.ensure_tunnel_then(
            label, lambda: self.run_cloud_action(label, work, on_done=done))

    def warn_if_passthrough(self, meta) -> bool:
        if not isinstance(meta, dict):
            return False
        self._update_accel_status(meta)
        warning = cloud_mod.passthrough_warning(
            meta.get("engine_status"), str(meta.get("engine") or ""))
        if not warning:
            return False
        self.set_status("警告: RVC 引擎未加载, 当前是直通假变声")
        self.append_cloud_log("警告: " + warning.replace("\n", " "))
        self._warn("RVC 引擎未加载 (直通假变声)", warning)
        return True

    # ------------------------------------------------------------- connection
    def require_ssh_info(self):
        try:
            kwargs = self.b.cloud_kwargs()
        except cloud_mod.CloudError as exc:
            self._error("SSH 信息有误", str(exc))
            return None
        # cloud_kwargs may have auto-filled fields from 登录指令.
        self._sync_cloud_fields()
        missing = self.b.ssh_missing(kwargs)
        if not missing:
            return kwargs
        if self._ask("还缺少 SSH 信息",
                     f"建立隧道/连接云端需要先补齐: {missing}。\n\n"
                     "这些在「云端」页填写 (密码只保存在本次会话内存中)。"
                     "现在去云端页填写吗?"):
            self.show_page("cloud")
        return None

    def _sync_tunnel_ui(self, message=None):
        active = self.b.tunnel_active()
        self.voice_tunnel_button.setText("断开隧道" if active else "一键建立隧道")
        if self.cloud_tunnel_button is not None:
            self.cloud_tunnel_button.setText("断开隧道" if active else "建立隧道")
        if message is not None:
            self.tunnel_label.setText(f"SSH 隧道: {message}")
        elif active:
            self.tunnel_label.setText(f"SSH 隧道: {self.b.tunnel.describe()}")
        else:
            self.tunnel_label.setText(
                "SSH 隧道: 未建立 (点「一键建立隧道」, 或测试连接/上传模型/"
                "开始变声时会自动建立)")
        self._refresh_nav_status()

    def start_tunnel_async(self, on_ready=None, on_failed=None):
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        try:
            local_port = int(self.s["server_port"] or 8765)
        except ValueError:
            local_port = 8765
        install_dir = self.s["cloud_install_dir"]
        fetch = not self.s["server_token"].strip()
        if self.b.tunnel_active():
            self.b.tunnel.stop(); self.b.tunnel = None
            self._sync_tunnel_ui()
        tunnel = cloud_mod.SSHTunnel(
            local_port=local_port, remote_port=8765, **kwargs)

        def work():
            message = tunnel.start()
            token, warning = "", ""
            if fetch:
                try:
                    token = cloud_mod.fetch_token(install_dir, **kwargs)
                except Exception as exc:
                    warning = (f"自动读取云端令牌失败: {exc} "
                               "(可手动填写令牌, 或重新一键部署)")
            return message, token, warning

        def done(result):
            message, token, warning = result
            self.b.tunnel = tunnel
            self._set_field("server_host", "127.0.0.1")
            self._set_field("server_port", str(local_port))
            if token:
                self._set_field("server_token", token)
                self.append_cloud_log(
                    "已自动读取云端令牌并填入变声页 (仅本次会话, 不写入日志)")
            if warning:
                self.append_cloud_log(warning)
                self.set_status(warning)
            self._sync_tunnel_ui(message)
            self.append_cloud_log(message)
            if not warning:
                self.set_status(message)
            if on_ready is not None:
                on_ready()

        def failed(exc):
            self._sync_tunnel_ui()
            if on_failed is not None:
                on_failed(exc)
            else:
                self._error("建立隧道失败",
                            f"SSH 隧道建立失败:\n{exc}\n\n请检查云端页的"
                            "主机/端口/密码 (或私钥), 确认实例正在运行后"
                            "点「一键建立隧道」重试。")

        self.run_async("建立 SSH 隧道", work, on_done=done, on_error=failed)

    def fetch_token_then(self, continue_fn):
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        install_dir = self.s["cloud_install_dir"]

        def done(token):
            if token:
                self._set_field("server_token", token)
                self.append_cloud_log(
                    "已自动读取云端令牌并填入变声页 (仅本次会话, 不写入日志)")
            continue_fn()

        def failed(exc):
            warning = (f"自动读取云端令牌失败: {exc} "
                       "(可手动填写令牌, 或重新一键部署)")
            self.append_cloud_log(warning)
            self.set_status(warning)
            continue_fn()

        self.run_async("读取云端令牌",
                       lambda: cloud_mod.fetch_token(install_dir, **kwargs),
                       on_done=done, on_error=failed)

    def ensure_tunnel_then(self, label, continue_fn):
        if getattr(self, "mode", "cloud") == "local":
            # Local mode connects straight to 127.0.0.1; the loopback
            # address must not be mistaken for the SSH tunnel endpoint.
            if self._local_server().running:
                continue_fn()
            else:
                self._warn(label, "本地服务未启动, 请先在主控台启动本地服务。")
            return
        try:
            host, _port = self.b.server_address()
        except adapter.ClientError as exc:
            self._error(label, str(exc))
            return
        if cloud_mod.needs_tunnel(host, self.b.tunnel_active()):
            self.start_tunnel_async(on_ready=continue_fn)
        elif (cloud_mod.is_loopback_host(host)
              and not self.s["server_token"].strip()):
            self.fetch_token_then(continue_fn)
        else:
            continue_fn()

    def run_cloud_action(self, label, work, on_done=None,
                         on_error_extra=None, _retried=False):
        def handle_error(exc):
            try:
                host, port = self.b.server_address()
            except adapter.ClientError:
                host, port = "127.0.0.1", 8765
            if (not _retried and getattr(self, "mode", "cloud") != "local"
                    and cloud_mod.is_connection_refused(exc)
                    and cloud_mod.needs_tunnel(host, self.b.tunnel_active())):
                message = cloud_mod.friendly_connection_error(
                    host, port, exc, tunnel_active=False)
                if self._ask("连接失败",
                             message + "\n\n是否现在建立隧道并重试?"):
                    self.ensure_tunnel_then(
                        label,
                        lambda: self.run_cloud_action(
                            label, work, on_done, on_error_extra,
                            _retried=True))
                    return
            if on_error_extra is not None:
                on_error_extra()
            if cloud_mod.is_connection_refused(exc):
                self._error(f"{label}失败",
                            cloud_mod.friendly_connection_error(
                                host, port, exc,
                                tunnel_active=self.b.tunnel_active()))
            else:
                self._error(f"{label}失败", f"{label}失败:\n{exc}")

        self.run_async(label, work, on_done=on_done, on_error=handle_error)

    def test_connection(self):
        def work():
            host, port = self.b.server_address()
            tcp_ms = adapter.test_tcp_connection(host, port)
            probe = self.b.make_client()
            try:
                ready = probe.connect(timeout=8.0)
            finally:
                probe.disconnect()
            return tcp_ms, ready

        def done(result):
            tcp_ms, ready = result
            self.set_status(
                f"连接成功: TCP {tcp_ms:.0f} ms, 引擎 {ready.get('engine', '?')}, "
                f"云端模型 {len(ready.get('models', []))} 个")
            if self.warn_if_passthrough(ready):
                return
            self._info("测试连接",
                       f"连接成功!\nTCP 建连: {tcp_ms:.0f} ms\n"
                       f"服务端版本: {ready.get('server_version', '?')}\n"
                       f"引擎: {ready.get('engine', '?')}\n"
                       f"云端模型: {len(ready.get('models', []))} 个")

        self.ensure_tunnel_then(
            "测试连接",
            lambda: self.run_cloud_action("测试连接", work, on_done=done))

    def _on_disconnected(self, reason):
        if self.b.streaming:
            self.set_status(f"连接已断开: {reason}")
            self._stop_streaming_ui()

    def _update_accel_status(self, meta):
        """CUDA Graph / prewarm / precision + cloud dry-voice state.

        These enable silently in the official GUI; surface them and
        warn once when one is abnormal instead of failing silently.
        """
        status = meta.get("engine_status") if isinstance(meta, dict) else None
        if not isinstance(status, dict) or not hasattr(self, "accel_labels"):
            return
        graph = status.get("cuda_graph")
        prewarm = status.get("cuda_graph_prewarm")
        precision = status.get("precision")
        precision_ok = status.get("precision_ok", True)
        model_loaded = bool(status.get("model_loaded"))
        def paint(key, text, ok):
            label = self.accel_labels[key]
            label.setText(text)
            label.setStyleSheet(
                "color: #3ddc84; font-weight: bold;" if ok else
                "color: #ff5252; font-weight: bold;")
        paint("cuda_graph", "● 已启用" if graph else "● 未启用",
              bool(graph))
        paint("prewarm",
              "● 已完成" if prewarm else
              "● 未完成" if model_loaded else "等待选模型",
              bool(prewarm))
        mode = status.get("precision_mode", "auto")
        paint("precision",
              {"fp16": "● FP16", "fp32": "● FP32", "cpu": "● CPU"}.get(
                  precision, "未检测") + f" ({mode})",
              precision in ("fp16", "fp32") and precision_ok is not False)
        if "articulation_pad_cloud" in status:
            where = ("本地服务干声"
                     if getattr(self, "mode", "cloud") == "local"
                     else "云端干声")
            self.articulation_status.setText(
                f"{where}: ✓ 有效" if status["articulation_pad_cloud"]
                else f"{where}: 无 (请录制)")
        problems = []
        if model_loaded and graph is False:
            problems.append("CUDA Graph 未启用, 推理会变慢")
        if model_loaded and graph and prewarm is False:
            problems.append("CUDA Graph 预热未完成, 首块可能卡顿")
        if precision_ok is False:
            problems.append("云端显卡不符合官方精度规则, 已回退 CPU 推理")
        graph_stats = status.get("cuda_graph_stats") or {}
        fallbacks = int(graph_stats.get("fallbacks", 0) or 0)
        if fallbacks > getattr(self, "_graph_fallbacks_seen", 0):
            self._graph_fallbacks_seen = fallbacks
            if model_loaded:
                problems.append(
                    f"CUDA Graph 中途回退 {fallbacks} 次, "
                    "部分推理已无加速, 延迟可能变大")
                self._accel_warned = False  # allow this warning once
        if problems and not getattr(self, "_accel_warned", False):
            self._accel_warned = True
            self._warn("云端加速状态异常", "\n".join(problems))

    def _on_stats(self, meta):
        if isinstance(meta, dict) and meta.get("inference_ms") is not None:
            self.b.last_inference_ms = float(meta["inference_ms"])
        self._update_accel_status(meta)
        self._update_latency_panel()
        if self.b.streaming and not self.b.passthrough_warned:
            if self.warn_if_passthrough(meta):
                self.b.passthrough_warned = True

    # ------------------------------------------------------------------ config
    def save_config_ui(self, path=None):
        try:
            saved = self.b.save_config_file(path)
        except (OSError, ValueError) as exc:
            self._error("保存配置失败", str(exc))
            return
        self.set_status(f"配置已保存到 {saved} (不含令牌/密码)")

    def load_config_ui(self, path=None):
        if path is None:
            path, _ = QFileDialog.getOpenFileName(
                self, "载入配置",
                str(adapter.default_config_path().parent),
                "JSON 配置 (*.json);;所有文件 (*)")
            if not path:
                return
        cfg = adapter.load_config(Path(path))
        self.b.config_data = cfg
        self.b.apply_loaded_config(cfg)
        self._sync_all_fields()
        self.refresh_devices(silent=True)
        self.refresh_model_list()
        self.set_status(f"配置已载入: {path} (令牌/密码需重新填写)")

    def _sync_all_fields(self):
        for key in list(self._fields):
            self._set_field(key, str(self.s.get(key, "")))
        self.wasapi_check.setChecked(bool(self.s["wasapi_exclusive"]))
        self.articulation_check.blockSignals(True)
        self.articulation_check.setChecked(bool(self.s["articulation_enabled"]))
        self.articulation_check.blockSignals(False)
        for key, value in self.s["params"].items():
            if key in self._param_widgets:
                self._set_param_widget(key, float(value))
        self.f0_combo.blockSignals(True)
        self.f0_combo.setCurrentText(self.s["params"]["f0_method"])
        self.f0_combo.blockSignals(False)
        entry = getattr(self, "bridge_ip_entry", None)
        if entry is not None:
            entry.setText(str(self.s.get("esp32_ip", "")))
        self._sync_cloud_fields()
        self._update_gpu_info()

    def _sync_cloud_fields(self):
        for key in ("cloud_host", "cloud_port", "cloud_user",
                    "cloud_key_path", "cloud_install_dir", "ssh_command"):
            if key in self._fields:
                self._set_field(key, str(self.s.get(key, "")))
        self.cloud_preset_hint_label.setText(self.b.cloud_preset_hint)
        for name, btn in self.preset_seg_buttons.items():
            btn.setChecked(name == self.s["cloud_preset"])
        for name, btn in self.gpu_seg_buttons.items():
            btn.setChecked(name == self.s["gpu_type"])

    # ------------------------------------------------------------ latency/ping
    def _ping_tick(self):
        client = self.b.client
        if client is not None and client.connected and not self._ping_inflight:
            self._ping_inflight = True

            def work():
                try:
                    client.ping()
                except Exception:
                    return None
                finally:
                    self._ping_inflight = False
                return None

            worker = adapter.Worker(work, self)
            worker.succeeded.connect(lambda _r: self._update_latency_panel())
            worker.failed.connect(lambda _e: self._update_latency_panel())
            worker.start()
            self._ping_worker = worker

    def _update_latency_panel(self):
        if not hasattr(self, "latency_labels"):
            return
        if getattr(self, "mode", "cloud") == "local":
            # Cloud RTT/buffer/drop values must never land in the
            # bridge status row under ESP32/发送缓冲 captions.
            self._refresh_bridge_stats()
            return
        audio = self.b.audio
        rtt = self.b.client.last_rtt_ms if self.b.client else None
        inference = self.b.last_inference_ms
        buffer_ms = audio.buffer_ms
        sample_ms = float(self.s["params"]["sample_length"]) * 1000.0
        now = time.monotonic()
        recent = (audio.recent_drops.count(now)
                  + audio.recent_underruns.count(now))
        values = {
            "rtt": f"{rtt:.0f} ms" if rtt is not None else "—",
            "inference": f"{inference:.1f} ms" if inference is not None else "—",
            "buffer": f"{buffer_ms:.0f} ms" if audio.active else "—",
            "drops": (f"{audio.dropped_blocks}/{audio.underruns}"
                      f"（近1分钟 {audio.recent_drops.count(now)}"
                      f"/{audio.recent_underruns.count(now)}）"),
            "e2e": (f"≈{sample_ms + rtt + inference + buffer_ms:.0f} ms"
                    if rtt is not None and inference is not None else "—"),
        }
        t = getattr(self, "_tokens", tokens_for("dark"))
        colors = {
            "rtt": t["red"] if (rtt or 0) > 300 else
                   t["amber"] if (rtt or 0) > 150 else t["text"],
            "drops": t["red"] if recent > 10 else
                     t["amber"] if recent > 0 else t["text"],
            "e2e": t["amber"] if (rtt is not None and inference is not None
                                  and sample_ms + rtt + inference
                                  + buffer_ms > 1000) else t["text"],
        }
        for key, label in self.latency_labels.items():
            label.setText(values[key])
            if key in colors:
                label.setStyleSheet(f"color: {colors[key]};")
            else:
                label.setStyleSheet("")

    # --------------------------------------------------------------- streaming
    def toggle_streaming(self):
        if self.b.streaming:
            self._stop_streaming()
            return
        self.ensure_tunnel_then("开始变声", self._start_streaming)

    def _start_streaming(self):
        self.start_button.setEnabled(False)

        def work():
            client = self.b.ensure_client()
            models = client.request_models()
            return client.ready_info, models

        def done(result):
            ready, models = result
            self._set_remote_models(models)
            self.b.streaming = True
            self.b.passthrough_warned = self.warn_if_passthrough(ready)
            self.start_button.setEnabled(True)
            self.start_button.setText("■  停止变声")
            self.refresh_devices(silent=True)
            audio = self.b.audio
            audio.mic = self.b.selected_device(
                self.b.input_devices, self.s["mic_device"])
            audio.out = self.b.selected_device(
                self.b.output_devices, self.s["output_device"])
            audio.wasapi_exclusive = bool(self.s["wasapi_exclusive"])
            audio.sample_length = float(self.s["params"]["sample_length"])
            audio.volume = float(self.s["params"]["local_output_volume"])
            missing = audio.start()
            if missing:
                self.set_status(
                    f"已连接云端 (引擎 {ready.get('engine', '?')}), "
                    f"但音频未启动: {missing}")
                self._warn("已连接, 音频未启动",
                           "与云端的连接和参数下发已成功, 但本地音频无法启动:"
                           f"\n\n{missing}\n\n连接保持中, 可继续测试延迟/模型; "
                           "修复后停止并重新开始变声。")
            else:
                self.set_status("变声中… 麦克风音频正在经云端处理后播放")
            self._refresh_nav_status()
            self._update_latency_panel()

        def failed():
            self.start_button.setEnabled(True)

        self.run_cloud_action("开始变声 (连接云端)", work, on_done=done,
                              on_error_extra=failed)

    def _stop_streaming_ui(self):
        self._input_level_db = None
        self._level_display = 0.0
        self._paint_level_meter()
        self.b.streaming = False
        self.b.audio.stop()
        self.start_button.setEnabled(True)
        self.start_button.setText("▶  开始变声")
        self._refresh_nav_status()

    def _stop_streaming(self):
        self._stop_streaming_ui()
        if self.b.client is not None:
            client, self.b.client = self.b.client, None
            threading.Thread(target=client.disconnect, daemon=True).start()
        self.set_status("已停止变声并断开连接")

    # ------------------------------------------------------------------ params
    def apply_preset_ui(self, name):
        rtt = self.b.client.last_rtt_ms if self.b.client else None
        params = adapter.apply_preset(
            self.b.current_params(), name, rtt_ms=rtt)
        for key, value in params.items():
            if key in self._param_widgets:
                self.s["params"][key] = float(value)
                self._set_param_widget(key, float(value))
        for preset_name, btn in self.preset_buttons.items():
            btn.setChecked(preset_name == name)
        chosen = adapter.preset_for_latency(rtt) if name == "自动调优" else name
        self.set_status(f"已应用预设「{chosen}」" +
                        (f" (往返 {rtt:.0f} ms)"
                         if name == "自动调优" and rtt else ""))
        self._on_param_changed()

    def _note_param_change(self, text):
        self._last_param_change = text

    def _on_param_changed(self):
        self.b.audio.volume = float(
            self.s["params"].get("local_output_volume", 1.0))
        self._debounce.start(400)

    def _flush_param_change(self):
        try:
            self.b.save_config_file()
        except (OSError, ValueError):
            pass
        client = self.b.client
        if client is not None and client.connected:
            config = self.b.current_server_config()

            def work():
                client.send_config(config)
                return None

            worker = adapter.Worker(work, self)
            worker.succeeded.connect(
                lambda _r: self.set_status(
                    ("✓ 参数已下发本地服务"
                     if getattr(self, "mode", "cloud") == "local"
                     else "✓ 参数已下发云端")
                    + (f": {self._last_param_change}"
                       if getattr(self, "_last_param_change", "")
                       else "")
                    + f" ({time.strftime('%H:%M:%S')})"))
            worker.failed.connect(
                lambda exc: self.set_status(f"参数下发失败: {exc}"))
            worker.start()
            self._config_worker = worker

    # ------------------------------------------------------------- articulation
    def record_articulation_pad(self):
        if self.b.streaming or self.b.audio.active:
            self._warn("录制干声", "变声进行中不能录制干声, 请先停止变声。")
            return
        if self._articulation_recording:
            return
        if adapter.sd is None:
            self._error("录制干声", "未安装 sounddevice, 无法录制本地麦克风。")
            return
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        install_dir = self.s["cloud_install_dir"].strip()
        self.refresh_devices(silent=True)
        mic = self.b.selected_device(self.b.input_devices, self.s["mic_device"])
        if mic is None:
            self._error("录制干声",
                        "未发现麦克风输入设备, 请检查后点「刷新设备」。")
            return
        try:
            default_index = adapter.sd.default.device[0]
        except Exception:
            default_index = None
        candidates = legacy.record_stream_candidates(
            mic, self.b.input_devices,
            float(self.s["params"]["sample_length"]),
            default_index=default_index)
        rate = candidates[0]["samplerate"]
        total_frames = int(rate * legacy.ARTICULATION_RECORD_SECONDS)
        used, chunks, recorded = {}, [], [0]
        cancel, done_evt, error_box = (threading.Event(), threading.Event(), {})

        dialog = QDialog(self)
        dialog.setWindowTitle("录制干声")
        dlay = QVBoxLayout(dialog)
        dlay.addWidget(_label("请对着麦克风连续说话 (清唱或朗读均可)", bold=True))
        dlay.addWidget(_label(f"设备:  {mic['label']}", muted=True))
        progress_text = _label("已录制 0.0 秒   剩余 5 秒")
        dlay.addWidget(progress_text)
        bar = QProgressBar(); bar.setRange(0, 100); bar.setValue(0)
        bar.setMinimumWidth(420)
        dlay.addWidget(bar)
        cancel_btn = _btn("取消", lambda: cancel.set())
        dlay.addWidget(cancel_btn)

        def _callback(data, frames, _time, _status):
            if cancel.is_set():
                return
            chunks.append(bytes(data))
            recorded[0] += frames
            if recorded[0] >= used.get("total_frames", total_frames):
                done_evt.set()

        def _record_thread():
            stream = None
            try:
                stream, cand, errors = legacy.open_record_stream(
                    adapter.sd, candidates, _callback,
                    wasapi_exclusive=bool(self.s["wasapi_exclusive"]))
                used.update(cand)
                used["total_frames"] = int(
                    cand["samplerate"] * legacy.ARTICULATION_RECORD_SECONDS)
                used["errors"] = errors
                deadline = (time.monotonic()
                            + legacy.ARTICULATION_RECORD_SECONDS + 2)
                while (not done_evt.is_set() and not cancel.is_set()
                       and time.monotonic() < deadline):
                    done_evt.wait(timeout=0.1)
            except Exception as exc:
                error_box["error"] = exc
            finally:
                if stream is not None:
                    try:
                        stream.stop(); stream.close()
                    except Exception:
                        pass
                # Marshal back to the UI thread via a queued signal.
                self.b.status.emit("__articulation_done__")

        def _finish():
            self._articulation_recording = False
            self.articulation_record_button.setEnabled(True)
            # Capture cancel BEFORE closing: QDialog.close() emits
            # rejected, which sets cancel — checking afterwards made
            # every completed recording report "录制已取消" (live
            # 2026-12-17).  Only the 取消 button / window X (before
            # recording completes) counts as a user cancel.
            cancelled = cancel.is_set()
            try:
                dialog.rejected.disconnect()
            except Exception:
                pass
            dialog.close()
            if cancelled:
                self.articulation_status.setText("录制已取消")
                self.set_status("干声录制已取消")
                return
            if "error" in error_box:
                self.articulation_status.setText("录制失败")
                self._error("录制干声失败",
                            f"麦克风录制失败: {error_box['error']}")
                return
            cur_rate = used.get("samplerate", rate)
            cur_total = used.get("total_frames", total_frames)
            if used:
                note = (f"干声录制设备: {used['note']} {used['label']} "
                        f"{cur_rate}Hz")
                if used.get("errors"):
                    note += f" (回退, 前序失败: {used['errors'][0]})"
                self.set_status(note)
            pcm = b"".join(chunks)[:cur_total * 2]
            peak_db = legacy.pcm16_peak_dbfs(pcm)
            seconds = len(pcm) / 2 / max(cur_rate, 1)
            # Detection before upload: an incomplete take or silence
            # must never reach the cloud as a valid pad.
            if seconds < legacy.ARTICULATION_RECORD_SECONDS - 1.0:
                self.articulation_status.setText(
                    f"录制不完整 (仅 {seconds:.1f} 秒), 未上传, 请重录")
                self._warn("录制干声",
                           f"只录到 {seconds:.1f} 秒 (需要约 "
                           f"{legacy.ARTICULATION_RECORD_SECONDS:.0f} 秒), "
                           "未上传云端。\n请检查麦克风后重新录制。")
                return
            if peak_db < -50.0:
                self.articulation_status.setText(
                    f"没录到声音 ({seconds:.1f} 秒, 峰值 {peak_db:.0f} dBFS), "
                    "未上传")
                self._warn("录制干声",
                           f"录了 {seconds:.1f} 秒但几乎没有声音 "
                           f"(峰值 {peak_db:.0f} dBFS), 未上传云端。\n"
                           "请确认选对麦克风、没有静音, 靠近麦克风"
                           "连续说话重录。")
                return
            if peak_db < legacy.ARTICULATION_QUIET_PEAK_DBFS:
                if not self._ask(
                        "干声太安静",
                        f"录到的声音很小 (峰值 {peak_db:.0f} dBFS), "
                        "咬字效果会很差。建议靠近麦克风大声连续说话重录。\n\n"
                        "仍要上传这段干声吗?"):
                    self.articulation_status.setText(
                        "干声太安静, 未上传 (请重录)")
                    return
            if self.mode == "local":
                root = Path(self.local_root_entry.text().strip())
                folder = self._find_under_root("rvc_articulation")
                if not folder.is_dir():
                    self._error("录制干声",
                                "未检测到咬字算法文件夹 rvc_articulation, "
                                "请确认 RVC 根目录装有咬字算法。")
                    return
                local_path = folder / "articulation_pad.wav"
            else:
                local_path = (adapter.default_config_path().parent
                              / "articulation_pad.wav")
            try:
                legacy.write_wav_pcm16(local_path, pcm, cur_rate)
            except OSError as exc:
                self._error("录制干声失败", f"保存干声失败: {exc}")
                return
            self.articulation_status.setText(
                f"录制完成 ({seconds:.1f} 秒, 峰值 {peak_db:.0f} dBFS), "
                "正在上传云端…")

            def _uploaded(remote):
                self.articulation_status.setText(
                    f"干声已上传云端 ✓ ({seconds:.1f} 秒, "
                    f"峰值 {peak_db:.0f} dBFS)")
                self._info("录制干声",
                           f"干声已上传到云端:\n{remote}\n\n"
                           "勾选「启用咬字算法」后开始变声即可生效。")

            def _upload_failed(_exc):
                self.articulation_status.setText("干声上传失败 (本地已保存)")

            if self.mode == "local":
                self.articulation_status.setText(
                    f"本地服务干声: ✓ 有效 ({seconds:.1f} 秒, "
                    f"峰值 {peak_db:.0f} dBFS, 电脑麦克风录制)")
                return
            self.run_async(
                "上传咬字干声",
                lambda: cloud_mod.upload_articulation_pad(
                    local_path, install_dir, **kwargs),
                on_done=_uploaded, on_error=_upload_failed)

        def _on_status(text):
            if text == "__articulation_done__":
                try:
                    self.b.status.disconnect(_on_status)
                except Exception:
                    pass
                _finish()

        self.b.status.connect(_on_status)
        tick = QTimer(dialog)

        def _tick():
            cur_rate = used.get("samplerate", rate)
            cur_total = used.get("total_frames", total_frames)
            elapsed = min(recorded[0] / cur_rate,
                          legacy.ARTICULATION_RECORD_SECONDS)
            live_peak = (legacy.pcm16_peak_dbfs(chunks[-1])
                         if chunks else -120.0)
            progress_text.setText(
                f"已录制 {elapsed:.1f} 秒   剩余 "
                f"{max(0, int(round(legacy.ARTICULATION_RECORD_SECONDS - elapsed)))} 秒"
                f"   当前峰值 {live_peak:.0f} dBFS"
                + ("   (没声音? 检查麦克风)" if elapsed > 1.0
                   and live_peak < -50.0 else ""))
            bar.setValue(int(min(recorded[0], cur_total)
                             / max(cur_total, 1) * 100))

        tick.timeout.connect(_tick)
        tick.start(100)
        dialog.rejected.connect(lambda: cancel.set())
        self._articulation_recording = True
        self.articulation_record_button.setEnabled(False)
        self.articulation_status.setText("录制中… 请连续说话约 5 秒")
        threading.Thread(target=_record_thread, daemon=True,
                         name="articulation-record").start()
        dialog.exec()

    # -------------------------------------------------------------------- cloud
    def _update_gpu_info(self):
        self.gpu_info_label.setText("")

    def _gpu_type_selected(self, gpu_type):
        self.s["gpu_type"] = gpu_type
        self.b.on_gpu_type_changed()
        self._update_gpu_info()

    def apply_cloud_preset_ui(self, preset):
        if self._deploy_running:
            for name, btn in self.preset_seg_buttons.items():
                btn.setChecked(name == self.b.last_cloud_preset)
            self.set_status("正在一键部署, 部署期间不能切换预设")
            return
        merged = self.b.apply_cloud_preset(preset)
        self._sync_cloud_fields()
        self._update_gpu_info()
        self.append_cloud_log(
            f"已切换云端预设: {merged['preset']} "
            "(已填 SSH 信息保留, 仅更新提示/默认目录)")
        self.set_status(f"云端预设: {merged['preset']} (已填 SSH 信息保留)")

    def append_cloud_log(self, text):
        if text == "__articulation_done__":
            return
        line = f"{time.strftime('%H:%M:%S')} {text}"
        self.cloud_log.appendPlainText(line)
        if self._deploy_running:
            self._deploy_step = str(text)
            self.deploy_status_label.setText(f"正在一键部署… {text}")
            self.deploy_log.appendPlainText(line)
            self._refresh_deploy_corner()

    def _deploy_elapsed(self):
        if not self._deploy_started_at:
            return ""
        secs = max(0, int(time.monotonic() - self._deploy_started_at))
        return f"已用 {secs // 60:02d}:{secs % 60:02d}"

    def _refresh_deploy_corner(self):
        if self._deploy_running:
            step = self._deploy_step or "准备中"
            self.set_status(
                f"正在一键部署… {self._deploy_elapsed()} | {step}"[:160])

    def _deploy_tick(self):
        if not self._deploy_running:
            self._deploy_timer.stop()
            return
        self.deploy_elapsed_label.setText(self._deploy_elapsed())
        self._refresh_deploy_corner()

    def _set_deploy_controls(self, enabled):
        for btn in self.preset_seg_buttons.values():
            btn.setEnabled(enabled)
        if self.cloud_deploy_button is not None:
            self.cloud_deploy_button.setEnabled(enabled)

    def _deploy_start_ui(self):
        self._deploy_running = True
        self._deploy_started_at = time.monotonic()
        self._deploy_step = "连接 SSH 并准备部署"
        self.deploy_status_label.setText("正在一键部署… 连接 SSH 并准备部署")
        self.deploy_elapsed_label.setText(self._deploy_elapsed())
        self.deploy_log.clear()
        self.deploy_log.appendPlainText(
            f"{time.strftime('%H:%M:%S')} 开始一键部署")
        self.deploy_bar.setRange(0, 0)  # indeterminate while deploying
        self._set_deploy_controls(False)
        self._refresh_deploy_corner()
        self._deploy_timer.start(500)

    def _deploy_step_ui(self, text):
        self._deploy_step = text
        self.deploy_status_label.setText(f"正在一键部署… {text}")
        self.append_cloud_log(text)

    def _deploy_finish_ui(self, ok, text):
        elapsed = self._deploy_elapsed()
        self._deploy_running = False
        self._deploy_step = text
        self._deploy_timer.stop()
        self.deploy_bar.setRange(0, 100)
        self.deploy_bar.setValue(100 if ok else 0)
        mark = "✅ 部署成功" if ok else "❌ 部署失败"
        self.deploy_status_label.setText(f"{mark}: {text}")
        self.deploy_elapsed_label.setText(
            f"{elapsed} (总耗时)" if elapsed else "")
        self.deploy_log.appendPlainText(
            f"{time.strftime('%H:%M:%S')} {mark}: {text}")
        self._set_deploy_controls(True)
        self.set_status(f"{mark}: {text}"[:160])

    def _browse_key(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择 SSH 私钥文件")
        if path:
            self._set_field("cloud_key_path", path)

    def recognize_ssh_command(self):
        try:
            parsed = adapter.parse_ssh_command(self.s["ssh_command"])
        except ValueError as exc:
            self._error("识别登录指令失败", str(exc))
            return
        self.b.apply_parsed_ssh(parsed)
        self._sync_cloud_fields()
        self.set_status(f"已识别: {self.s['cloud_user']}@{parsed['host']}"
                        f":{self.s['cloud_port']}")
        self.append_cloud_log(f"识别登录指令: {parsed}")

    def cloud_test(self):
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        self.run_async(
            "SSH 测试连接", lambda: cloud_mod.test_ssh(**kwargs),
            on_done=lambda msg: (self.append_cloud_log(msg),
                                 self.set_status(msg)))

    def cloud_detect_gpu(self):
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return

        def done(result):
            name = result.get("gpu_name") or "(未检测到)"
            recommended = result.get("recommended_gpu_type", "")
            if recommended:
                self._gpu_type_selected(recommended)
                for n, btn in self.gpu_seg_buttons.items():
                    btn.setChecked(n == recommended)
            self.append_cloud_log(
                f"显卡检测: {name}, 推荐包类型: {recommended} "
                "(已自动选中, 可手动改选)")
            self.set_status(f"显卡: {name} -> {recommended}")

        self.run_async("检测显卡",
                       lambda: cloud_mod.detect_gpu_remote(**kwargs),
                       on_done=done)

    def cloud_probe_dir(self):
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return

        def done(result):
            self._set_field("cloud_install_dir", result["install_dir"])
            self.append_cloud_log(result["message"] + " (可手动修改)")
            self.set_status(result["message"])

        def failed(exc):
            self.append_cloud_log(f"探测目录失败: {exc}")
            self._warn("探测目录失败",
                       f"{exc}\n\n请手动填写「远程工作目录」后继续。")

        self.run_async("测试连接并探测目录",
                       lambda: cloud_mod.probe_remote_work_dir(**kwargs),
                       on_done=done, on_error=failed)

    def cloud_deploy(self):
        if self._deploy_running:
            self.set_status("正在一键部署, 请等待部署完成")
            return
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        install_dir = self.s["cloud_install_dir"].strip()
        if not install_dir:
            self._warn("缺少远程工作目录",
                       "请先填写「远程工作目录」: 选 AutoDL/优云智算预设会"
                       "自动预填, 自定义配置可点「测试连接并探测目录」自动"
                       "探测, 也可手动填写。")
            return
        gpu_type = adapter.normalize_gpu_type(self.s["gpu_type"])
        package_url = cloud_mod.migrate_package_url(
            self.s["cloud_package_url"], gpu_type)
        env_pack_url = self.s["cloud_env_pack_url"].strip()
        try:
            cloud_mod.env_pack_from_url(env_pack_url)
        except cloud_mod.CloudError as exc:
            self._warn("环境包链接配置有误", str(exc))
            return

        def work():
            return cloud_mod.deploy_and_start(
                install_dir=install_dir, gpu_type=gpu_type,
                package_url=package_url, env_pack_url=env_pack_url,
                log=lambda text: self.b.log.emit(text), **kwargs)

        def done(result):
            self._set_field("server_token", result["token"])
            self._set_field("server_host", "127.0.0.1")
            self._set_field("server_port", str(result.get("port") or "8765"))
            self.append_cloud_log(f"部署完成, 状态: {result['status']}")
            if result.get("gpu_name"):
                self.append_cloud_log(
                    f"显卡: {result['gpu_name']} (部署包类型: "
                    f"{result.get('gpu_type')}, {result.get('package_file')})")
            if result.get("rvc_root"):
                self.append_cloud_log(f"RVC 根目录: {result['rvc_root']}")
            if result.get("deps_status"):
                self.append_cloud_log(f"依赖状态: {result['deps_status']}")
            self._deploy_step_ui(
                "云端服务已启动, 令牌与端口已填入变声页, "
                "正在自动建立 SSH 隧道…")
            if self.b.client is not None:
                self.b.client.disconnect()
                self.b.client = None
            deps_ok = result.get("deps_ok", True)
            deps_warning = (
                "" if deps_ok else
                "\n\n警告: RVC 依赖未就绪, 引擎将直通假变声。\n"
                f"{result.get('deps_status', '')}\n"
                "请点云端页「环境修复」或重新一键部署, 修好前不要开始变声。")
            if not deps_ok:
                self._deploy_step_ui(
                    "警告: 部署完成但 RVC 依赖未就绪, 当前只能直通假变声, "
                    "正在自动建立 SSH 隧道…")

            def tunnel_ready():
                self._deploy_finish_ui(
                    True, "云端服务已部署并启动, SSH 隧道已自动建立"
                    + ("" if deps_ok else " (警告: RVC 依赖未就绪)"))
                if deps_ok:
                    self._info("部署完成",
                               "云端服务已部署并启动, SSH 隧道已自动建立, "
                               "令牌与端口已填入变声页。\n回变声页上传模型 / "
                               "测试连接 / 开始变声即可。")
                else:
                    self._warn("部署完成, 但 RVC 依赖未就绪",
                               "云端服务已启动, SSH 隧道已自动建立, "
                               "令牌与端口已填入变声页。" + deps_warning)

            def tunnel_failed(exc):
                self._deploy_finish_ui(
                    True, f"云端已部署并启动, 但 SSH 隧道建立失败: {exc}")
                self._warn("部署成功, 隧道建立失败",
                           "云端服务已部署并启动, 令牌与端口已填入变声页, "
                           f"但 SSH 隧道建立失败:\n{exc}\n\n请检查云端页 SSH "
                           "信息后, 点变声页「一键建立隧道」或云端页"
                           "「建立隧道」重试。" + deps_warning)

            if (not self.s["cloud_host"].strip()
                    and not self.s["ssh_command"].strip()):
                tunnel_failed(cloud_mod.CloudError(
                    "SSH 地址为空, 无法自动建立隧道"))
            else:
                self.start_tunnel_async(on_ready=tunnel_ready,
                                        on_failed=tunnel_failed)

        def failed(exc):
            self._deploy_finish_ui(False, str(exc))
            self._error("一键部署失败",
                        f"部署失败:\n{exc}\n\n云端页「一键部署进度」面板保留了"
                        "完整日志, 可据此排查后重试。")

        self._deploy_start_ui()
        self.run_async("一键部署并启动云端", work, on_done=done,
                       on_error=failed)

    def cloud_service(self, action):
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        install_dir = self.s["cloud_install_dir"]
        labels = {"start": "启动服务", "stop": "停止服务",
                  "restart": "重启服务", "status": "刷新状态"}
        self.run_async(
            labels[action],
            lambda: cloud_mod.service_action(
                action, install_dir=install_dir, **kwargs),
            on_done=lambda msg: (self.append_cloud_log(msg),
                                 self.set_status(msg)))

    def cloud_repair(self):
        if not self._ask("环境修复",
                         "将删除云端 venv 并重新安装依赖, 然后重启服务。继续?"):
            return
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        install_dir = self.s["cloud_install_dir"]

        def done(msg):
            self.append_cloud_log(msg)
            if "依赖验证失败" in msg or "未完全成功" in msg:
                self.set_status("警告: 环境修复后依赖仍未就绪, "
                                "引擎仍是直通假变声")
                self._warn("环境修复未完全成功", msg)
            else:
                self.set_status("环境修复完成")
                self._info("环境修复完成", msg)

        self.run_async(
            "环境修复",
            lambda: cloud_mod.repair_environment(
                install_dir=install_dir,
                env_pack_url=self.s["cloud_env_pack_url"].strip(),
                log=lambda text: self.b.log.emit(text), **kwargs),
            on_done=done)

    def cloud_download_log(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "保存云端日志", "rvccloud-server.log", "日志 (*.log)")
        if not path:
            return
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        install_dir = self.s["cloud_install_dir"]
        self.run_async(
            "下载日志",
            lambda: cloud_mod.download_log(
                path, install_dir=install_dir, **kwargs),
            on_done=lambda saved: self.set_status(f"日志已保存到 {saved}"))

    def cloud_toggle_tunnel(self):
        if self.b.tunnel_active():
            self.b.tunnel.stop(); self.b.tunnel = None
            self._sync_tunnel_ui()
            self.set_status("隧道已断开")
            return
        self.start_tunnel_async()

    def cloud_delete(self):
        install_dir = self.s["cloud_install_dir"]
        if not self._ask("删除部署",
                         f"将停止云端服务并删除整个安装目录:\n{install_dir}\n\n"
                         "其中的云端模型也会一并删除且不可恢复。确定继续?"):
            return
        kwargs = {}
        if self.mode != "local":
            kwargs = self.require_ssh_info()
            if kwargs is None:
                return
        self.run_async(
            "删除部署",
            lambda: cloud_mod.delete_deployment(
                install_dir=install_dir, **kwargs),
            on_done=lambda msg: (self.append_cloud_log(msg),
                                 self.set_status(msg)))

    def cloud_balance(self):
        token = self.s["autodl_token"]
        endpoint = self.s["autodl_endpoint"].strip()
        self.run_async(
            "查询 AutoDL 余额",
            lambda: cloud_mod.autodl_balance(token, endpoint),
            on_done=lambda msg: self.autodl_result_label.setText(msg))

    # -------------------------------------------------------------------- misc
    def closeEvent(self, event):
        entry = getattr(self, "bridge_ip_entry", None)
        if entry is not None:
            self.s["esp32_ip"] = entry.text().strip()
        try:
            self.b.save_config_file()
        except (OSError, ValueError):
            pass
        # Never leave the local server orphaned holding the port/GPU.
        srv = getattr(self, "_local_srv", None)
        if srv is not None and srv.running:
            srv.stop()
        self.b.shutdown()
        super().closeEvent(event)
