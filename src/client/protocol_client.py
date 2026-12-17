"""Client side of the RVCLink protocol.

One background receiver thread dispatches incoming frames to callbacks
and resolves synchronous waiters (MODELS, MODEL_STATE, UPLOAD_STATE,
PONG…).  Sends are serialised with a lock so the audio thread, GUI
thread and upload thread can share one connection.
"""

from __future__ import annotations

import hashlib
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from common import protocol as proto
else:
    from common import protocol as proto

UPLOAD_CHUNK_SIZE = 256 * 1024


class ClientError(Exception):
    """Connection / protocol failure with a user-readable message."""


def test_tcp_connection(host: str, port: int, timeout: float = 5.0) -> float:
    """Open a bare TCP connection; return connect time in milliseconds."""
    started = time.perf_counter()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            pass
    except OSError as exc:
        raise ClientError(f"无法连接 {host}:{port}: {exc}") from exc
    return (time.perf_counter() - started) * 1000.0


class RVCClient:
    """Synchronous API over one authenticated connection.

    Callbacks (all optional, called from the receiver thread — GUI code
    must marshal them back to the UI thread itself):
    ``on_audio(meta, pcm)``, ``on_stats(meta)``, ``on_models(models)``,
    ``on_model_state(meta)``, ``on_upload_state(meta)``,
    ``on_error(meta)``, ``on_disconnect(reason)``.
    """

    def __init__(
        self,
        host: str,
        port: int,
        token: str = "",
        on_audio: Optional[Callable] = None,
        on_stats: Optional[Callable] = None,
        on_models: Optional[Callable] = None,
        on_model_state: Optional[Callable] = None,
        on_upload_state: Optional[Callable] = None,
        on_error: Optional[Callable] = None,
        on_disconnect: Optional[Callable] = None,
    ):
        self.host = host
        self.port = int(port)
        self.token = token
        self.on_audio = on_audio
        self.on_stats = on_stats
        self.on_models = on_models
        self.on_model_state = on_model_state
        self.on_upload_state = on_upload_state
        self.on_error = on_error
        self.on_disconnect = on_disconnect

        self.sock: Optional[socket.socket] = None
        self.ready_info: dict = {}
        self.models: list = []
        self.current_model: Optional[str] = None
        self.last_stats: dict = {}
        self.last_rtt_ms: Optional[float] = None

        self._send_lock = threading.Lock()
        self._receiver: Optional[threading.Thread] = None
        self._closed = threading.Event()
        self._waiters: Dict[int, list] = {}
        self._waiters_lock = threading.Lock()
        self._ping_seq = 0
        # Phase-1 per-block timing (client monotonic clock only; the
        # server reports its own durations, clocks are never mixed).
        self._audio_send_mono: Dict[int, float] = {}
        self.last_audio_timing: dict = {}
        self.audio_timing_history: list = []

    # -- lifecycle -----------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self.sock is not None and not self._closed.is_set()

    def connect(self, timeout: float = 8.0) -> dict:
        """Connect, send HELLO, wait for READY. Returns the READY meta."""
        if self.connected:
            return self.ready_info
        try:
            sock = socket.create_connection((self.host, self.port), timeout=timeout)
        except OSError as exc:
            raise ClientError(f"无法连接 {self.host}:{self.port}: {exc}") from exc
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(None)
        self.sock = sock
        self._closed.clear()
        self._receiver = threading.Thread(
            target=self._receive_loop, name="rvc-client-recv", daemon=True
        )
        self._receiver.start()
        try:
            waiter = self._register_waiter(proto.READY)
            self._send(proto.HELLO, {
                "token": self.token,
                "client": "RVCLink-rebuilt",
                "protocol_version": proto.PROTOCOL_VERSION,
            })
            meta = self._await_waiter(proto.READY, waiter, timeout=timeout)
        except Exception:
            self.disconnect(send_bye=False)
            raise
        self.ready_info = meta
        self.models = meta.get("models", [])
        return meta

    def disconnect(self, send_bye: bool = True) -> None:
        if self.sock is None:
            return
        sock, self.sock = self.sock, None
        self._closed.set()
        if send_bye:
            try:
                proto.send_message(sock, proto.BYE, {})
            except OSError:
                pass
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        self._fail_all_waiters(ClientError("连接已断开"))

    # -- requests --------------------------------------------------------------
    def send_config(self, config: dict) -> dict:
        """Send CONFIG and wait for the STATS acknowledgement."""
        self._require_connected()
        return self._send_and_wait(proto.CONFIG, {"config": config},
                                   proto.STATS, timeout=10.0)

    def request_models(self, timeout: float = 10.0) -> list:
        self._require_connected()
        meta = self._send_and_wait(proto.MODELS_REQ, {}, proto.MODELS,
                                   timeout=timeout)
        return meta.get("models", [])

    def set_model(self, name: str, timeout: float = 180.0) -> dict:
        # Model load + engine warmup (HuBERT/RMVPE/CUDA graphs) can
        # take ~30 s on first selection; verified live on a 4090D.
        self._require_connected()
        meta = self._send_and_wait(proto.SET_MODEL, {"name": name},
                                   proto.MODEL_STATE, timeout=timeout)
        if meta.get("ok"):
            self.current_model = meta.get("name")
        return meta

    def delete_model(self, name: str, timeout: float = 15.0) -> dict:
        self._require_connected()
        return self._send_and_wait(proto.MODEL_DELETE, {"name": name},
                                   proto.MODEL_STATE, timeout=timeout)

    def ping(self, timeout: float = 5.0) -> float:
        """Send PING, return round-trip latency in milliseconds."""
        self._require_connected()
        self._ping_seq += 1
        ping_id = self._ping_seq
        started = time.perf_counter()
        waiter = self._register_waiter(proto.PONG)
        self._send(proto.PING, {"id": ping_id, "client_ts": time.time()})
        while True:
            meta = self._await_waiter(proto.PONG, waiter, timeout=timeout)
            if meta.get("id") in (ping_id, None):
                break
            waiter = self._register_waiter(proto.PONG)
        self.last_rtt_ms = (time.perf_counter() - started) * 1000.0
        return self.last_rtt_ms

    def upload_model(
        self,
        path,
        progress: Optional[Callable[[int, int], None]] = None,
        timeout: float = 120.0,
    ) -> dict:
        """Chunked upload with SHA-256; ``progress(sent, total)`` per chunk."""
        self._require_connected()
        path = Path(path)
        if not path.is_file():
            raise ClientError(f"文件不存在: {path}")
        size = path.stat().st_size
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(block)

        state = self._send_and_wait(
            proto.UPLOAD_BEGIN,
            {"name": path.name, "size": size, "sha256": digest.hexdigest()},
            proto.UPLOAD_STATE, timeout=30.0)
        if not state.get("ok"):
            raise ClientError(state.get("message", "服务端拒绝上传"))

        sent = 0
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                state = self._send_and_wait(
                    proto.UPLOAD_CHUNK, {"name": path.name},
                    proto.UPLOAD_STATE, timeout=timeout, binary=chunk)
                sent += len(chunk)
                if not state.get("ok"):
                    raise ClientError(state.get("message", "上传中断"))
                if progress:
                    progress(sent, size)
        state = self._send_and_wait(proto.UPLOAD_END, {"name": path.name},
                                    proto.UPLOAD_STATE, timeout=timeout)
        if not state.get("ok"):
            raise ClientError(state.get("message", "上传校验失败"))
        if progress:
            progress(size, size)
        return state

    def send_audio(self, pcm: bytes, seq: int, sample_rate: int = 48000) -> None:
        self._require_connected()
        # Stamp before the send so the round trip includes socket write.
        self._audio_send_mono[int(seq)] = time.perf_counter()
        if len(self._audio_send_mono) > 512:
            for old in sorted(self._audio_send_mono)[:-512]:
                del self._audio_send_mono[old]
        self._send(proto.AUDIO_IN, {
            "seq": seq, "sample_rate": sample_rate, "channels": 1,
            "client_ts": time.time(),
        }, pcm)

    def note_playback_enqueue(self, seq, buffered_ms: float) -> None:
        """Record jitter-buffer enqueue for one block (app callback).

        ``buffered_ms`` is audio already queued ahead of this block, so
        the estimated wait before its first sample plays is that much
        (exact per-sample playback start is not reliably measurable
        once blocks merge in the byte buffer, and is not claimed).
        """
        timing = self.last_audio_timing
        if timing.get("seq") != seq:
            return
        timing["playback_enqueue_mono"] = time.perf_counter()
        timing["buffered_ahead_ms"] = round(float(buffered_ms), 3)
        timing["estimated_playback_wait_ms"] = round(float(buffered_ms), 3)

    # -- internals -------------------------------------------------------------
    def _require_connected(self) -> None:
        if not self.connected:
            raise ClientError("尚未连接云端服务")

    def _send(self, msg_type: int, meta: dict, binary: bytes = b"") -> None:
        if self.sock is None:
            raise ClientError("尚未连接云端服务")
        with self._send_lock:
            try:
                proto.send_message(self.sock, msg_type, meta, binary)
            except OSError as exc:
                raise ClientError(f"发送失败: {exc}") from exc

    def _register_waiter(self, msg_type: int):
        """Register a waiter BEFORE sending, so a fast reply cannot be
        dispatched before anyone is waiting for it."""
        event = threading.Event()
        box: dict = {}
        with self._waiters_lock:
            self._waiters.setdefault(msg_type, []).append((event, box))
        return event, box

    def _cancel_waiter(self, msg_type: int, waiter) -> None:
        with self._waiters_lock:
            waiters = self._waiters.get(msg_type, [])
            self._waiters[msg_type] = [w for w in waiters if w[0] is not waiter[0]]

    def _send_and_wait(self, send_type, meta, expect_type, timeout,
                       binary: bytes = b"") -> dict:
        waiter = self._register_waiter(expect_type)
        try:
            self._send(send_type, meta, binary)
        except Exception:
            self._cancel_waiter(expect_type, waiter)
            raise
        return self._await_waiter(expect_type, waiter, timeout=timeout)

    def _await_waiter(self, msg_type: int, waiter, timeout: float) -> dict:
        event, box = waiter
        if not event.wait(timeout):
            with self._waiters_lock:
                waiters = self._waiters.get(msg_type, [])
                self._waiters[msg_type] = [w for w in waiters if w[0] is not event]
            raise ClientError(f"等待 {proto.describe(msg_type)} 超时 ({timeout:.0f}s)")
        if "error" in box:
            raise box["error"]
        return box.get("meta", {})

    def _resolve_waiters(self, msg_type: int, meta: dict) -> None:
        with self._waiters_lock:
            waiters = self._waiters.pop(msg_type, [])
        # FIFO: only the oldest waiter consumes this frame; the rest keep
        # waiting for subsequent frames of the same type.
        if not waiters:
            return
        event, box = waiters[0]
        box["meta"] = meta
        event.set()
        if len(waiters) > 1:
            with self._waiters_lock:
                self._waiters[msg_type] = waiters[1:] + self._waiters.get(msg_type, [])

    def _fail_all_waiters(self, error: Exception) -> None:
        with self._waiters_lock:
            all_waiters = [w for waiters in self._waiters.values() for w in waiters]
            self._waiters.clear()
        for event, box in all_waiters:
            box["error"] = error
            event.set()

    def _receive_loop(self) -> None:
        reason = "服务端关闭了连接"
        try:
            while not self._closed.is_set() and self.sock is not None:
                frame = proto.recv_message(self.sock)
                if frame is None:
                    break
                msg_type, meta, binary = frame
                self._dispatch(msg_type, meta, binary)
        except (proto.ProtocolError, ConnectionError, OSError) as exc:
            reason = str(exc)
        finally:
            was_connected = not self._closed.is_set()
            self._closed.set()
            self._fail_all_waiters(ClientError(f"连接已断开: {reason}"))
            if was_connected and self.on_disconnect:
                try:
                    self.on_disconnect(reason)
                except Exception:
                    pass

    def _dispatch(self, msg_type: int, meta: dict, binary: bytes) -> None:
        if msg_type == proto.AUDIO_OUT:
            recv_mono = time.perf_counter()
            seq = meta.get("seq")
            sent_mono = (self._audio_send_mono.pop(int(seq), None)
                         if isinstance(seq, int) else None)
            self.last_audio_timing = {
                "seq": seq,
                "session_id": meta.get("session_id"),
                "client_roundtrip_ms": (
                    round((recv_mono - sent_mono) * 1000.0, 3)
                    if sent_mono is not None else None),
                "client_receive_mono": recv_mono,
                "server_timing": meta.get("timing") or {},
            }
            self.audio_timing_history.append(self.last_audio_timing)
            del self.audio_timing_history[:-512]
            if self.on_audio:
                self.on_audio(meta, binary)
            return
        if msg_type == proto.MODELS:
            self.models = meta.get("models", [])
            self.current_model = meta.get("current_model", self.current_model)
            if self.on_models:
                self.on_models(self.models)
        elif msg_type == proto.STATS:
            self.last_stats = meta
            if self.on_stats:
                self.on_stats(meta)
        elif msg_type == proto.MODEL_STATE:
            if self.on_model_state:
                self.on_model_state(meta)
        elif msg_type == proto.UPLOAD_STATE:
            if self.on_upload_state:
                self.on_upload_state(meta)
        elif msg_type == proto.ERROR:
            # An ERROR answering HELLO must fail connect(); other errors
            # are surfaced via callback and also fail pending waiters for
            # READY only, so an unrelated error cannot kill an upload.
            if self.on_error:
                self.on_error(meta)
            with self._waiters_lock:
                has_ready_waiter = bool(self._waiters.get(proto.READY))
            if has_ready_waiter:
                self._fail_all_waiters(
                    ClientError(meta.get("message", "服务端返回错误"))
                )
                return
        self._resolve_waiters(msg_type, meta)
