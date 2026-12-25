"""Qt adapter: re-export the headless service with Qt marshalling.

The business logic lives in ``client.service`` (shared with the
PanelUI bridge).  This module only adapts it to Qt: backend events
become Qt signals so receiver/audio/worker threads never touch
widgets, and ``run_async`` delivers callbacks on the UI thread via
QThread exactly as before the extraction.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, QThread, Signal

from client import service as _service
from client.service import (  # noqa: F401  (re-exported for window.py)
    APP_VERSION,
    SAMPLE_RATE,
    WIRE_IN_RATE,
    AudioEngine,
    ClientError,
    Event,
    F0_METHODS,
    GPU_TYPES,
    PARAM_DEFS,
    PRECISION_MODES,
    PRESET_NAMES,
    cloud_mod,
    apply_preset,
    default_config_path,
    legacy,
    load_config,
    normalize_gpu_type,
    np,
    parse_ssh_command,
    preset_for_latency,
    save_config,
    sd,
    test_tcp_connection,
)


class Worker(QThread):
    """Run one blocking core call off the UI thread (Qt version)."""

    succeeded = Signal(object)
    failed = Signal(object)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):  # noqa: D102 - QThread entry
        try:
            result = self._fn()
        except Exception as exc:  # noqa: BLE001 - surfaced to UI
            self.failed.emit(exc)
        else:
            self.succeeded.emit(result)


class Backend(QObject, _service.Backend):
    """service.Backend with Qt signals instead of plain Events."""

    status = Signal(str)
    log = Signal(str)
    models_changed = Signal(object)
    stats = Signal(object)
    disconnected = Signal(str)
    host_key_confirm = Signal(str, str, str, object, object)

    def __init__(self):
        QObject.__init__(self)
        _service.Backend.__init__(self)
        # The service __init__ created plain Events as instance
        # attributes, shadowing the class signals; drop them so
        # self.status etc. resolve to the Qt signals, then rewire
        # the audio engine's events into them.
        for name in ("status", "log", "models_changed", "stats",
                     "disconnected", "host_key_confirm"):
            self.__dict__.pop(name, None)
        self.audio.status.disconnect()
        self.audio.log.disconnect()
        self.audio.status.connect(lambda text: self.status.emit(text))
        self.audio.log.connect(lambda text: self.log.emit(text))
        self.confirm_host_key_handler = self._confirm_host_key_qt

    def _confirm_host_key_qt(self, hostname, key_name, fingerprint):
        event = threading.Event()
        box: dict = {}
        self.host_key_confirm.emit(hostname, key_name, fingerprint,
                                   event, box)
        event.wait(timeout=180)
        return bool(box.get("ok"))

    def run_async(self, label, fn, on_done=None, on_error=None):
        self.status.emit(f"{label}…")
        worker = Worker(fn, self)
        self._workers.append(worker)

        def _done(result):
            self._workers.remove(worker)
            self.status.emit(f"{label}完成")
            if on_done:
                on_done(result)

        def _failed(exc):
            self._workers.remove(worker)
            self.status.emit(f"{label}失败: {exc}")
            if on_error:
                on_error(exc)

        worker.succeeded.connect(_done)
        worker.failed.connect(_failed)
        worker.start()
        return worker
