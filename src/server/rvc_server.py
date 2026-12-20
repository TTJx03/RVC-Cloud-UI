"""RVCLink cloud server (clean-room rebuild).

TCP server speaking the protocol in ``common/protocol.py``:

* token authentication on HELLO -> READY
* CONFIG stored per connection, acknowledged with STATS
* PING/PONG, MODELS_REQ/MODELS, SET_MODEL/MODEL_STATE
* chunked model UPLOAD (BEGIN/CHUNK/END) with SHA-256 verification
* MODEL_DELETE, AUDIO_IN -> engine -> AUDIO_OUT, ERROR, BYE

Run directly::

    python3 src/server/rvc_server.py --host 127.0.0.1 --port 8765 \
        --token-file token.txt --models-dir models

or as a module with ``src`` on ``PYTHONPATH``::

    PYTHONPATH=src python3 -m server.rvc_server --help

Real RVC inference is provided by an external engine adapter inside the
user's RVC environment (see ``engine.py``); the bundled default is a
NumPy passthrough so the streaming chain is testable anywhere.
"""

from __future__ import annotations

import argparse
import collections
import hashlib
import hmac
import logging
import os
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Optional

# Allow running both as `python -m server.rvc_server` (src on PYTHONPATH)
# and as a plain script path (deploy.sh / manual runs).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from common import protocol as proto
    from server.engine import create_engine, run_engine
else:
    from common import protocol as proto
    from server.engine import create_engine, run_engine

log = logging.getLogger("rvc_server")

SERVER_VERSION = "1.0.0-cleanroom"
DEFAULT_PORT = 8765
DEFAULT_SAMPLE_RATE = 48000
MODEL_EXTENSIONS = {".pth", ".index"}
MAX_UPLOAD_SIZE = 2 * 1024 * 1024 * 1024  # 2 GiB ceiling for one model file
STATS_EVERY_N_FRAMES = 50
# Phase-1 producer/consumer decoupling.  One cloud instance serves one
# user / one realtime stream, so each connection gets exactly one
# inference worker.  Queues are bounded in *blocks*; at the 本地同款
# 0.26 s block, 12 blocks ≈ 3.1 s of audio — far beyond normal jitter
# (inference ~21 ms vs a 260 ms block), so dropping only ever triggers
# under sustained overload, where the queued audio is already stale
# beyond the client's jitter buffer.  Drops are counted, logged and
# reported in STATS, never silent.
DEFAULT_AUDIO_QUEUE_BLOCKS = 12
TIMING_HISTORY = 512


def _percentile(values, pct: float):
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1,
              max(0, int(round(pct / 100.0 * (len(ordered) - 1)))))
    return round(float(ordered[idx]), 3)


def _summarise(values) -> dict:
    vals = list(values)
    if not vals:
        return {"count": 0, "p50": None, "p95": None, "p99": None,
                "max": None}
    return {
        "count": len(vals),
        "p50": _percentile(vals, 50),
        "p95": _percentile(vals, 95),
        "p99": _percentile(vals, 99),
        "max": round(float(max(vals)), 3),
    }


class _JobQueue:
    """Bounded FIFO for audio jobs + control jobs (phase 1).

    Audio jobs are droppable oldest-first when the queue is full so a
    producer never blocks on a slow consumer; control jobs (model
    switch/delete) are never dropped and keep their FIFO position
    relative to audio, which preserves ordering semantics.  Backlog is
    tracked in blocks *and* milliseconds of audio.
    """

    def __init__(self, capacity: int):
        self.capacity = max(1, int(capacity))
        self._items = collections.deque()
        self._cond = threading.Condition()
        self.peak_depth = 0
        self.dropped = 0

    def put_audio(self, job: dict) -> list:
        """Enqueue an audio job; return dropped oldest audio jobs."""
        dropped = []
        with self._cond:
            while self._audio_depth_locked() >= self.capacity:
                victim = next((j for j in self._items
                               if j.get("kind") == "audio"), None)
                if victim is None:
                    break
                self._items.remove(victim)
                dropped.append(victim)
            self._items.append(job)
            self.dropped += len(dropped)
            self.peak_depth = max(self.peak_depth, len(self._items))
            self._cond.notify()
        return dropped

    def put_control(self, job: dict) -> None:
        with self._cond:
            self._items.append(job)
            self.peak_depth = max(self.peak_depth, len(self._items))
            self._cond.notify()

    def get(self, timeout: float = 0.2):
        with self._cond:
            if not self._items:
                self._cond.wait(timeout)
            if self._items:
                return self._items.popleft()
            return None

    def discard_all(self) -> list:
        with self._cond:
            items = list(self._items)
            self._items.clear()
            return items

    def _audio_depth_locked(self) -> int:
        return sum(1 for j in self._items if j.get("kind") == "audio")

    def snapshot(self) -> dict:
        with self._cond:
            audio = [j for j in self._items if j.get("kind") == "audio"]
            return {
                "depth": len(self._items),
                "audio_depth": len(audio),
                "capacity_blocks": self.capacity,
                "backlog_ms": round(
                    sum(j.get("duration_ms", 0.0) for j in audio), 1),
                "peak_depth": self.peak_depth,
                "dropped": self.dropped,
            }


class _OutQueue:
    """Bounded audio lane + priority control lane for the sender.

    Control frames (PONG/STATS/MODEL_STATE/ERROR…) overtake queued
    audio so RTT measurement and state replies are not stuck behind a
    backlog; audio frames keep strict FIFO order among themselves.
    The audio lane drops oldest when full so the inference worker
    never blocks on a slow TCP send.
    """

    def __init__(self, capacity: int):
        self.capacity = max(1, int(capacity))
        self._audio = collections.deque()
        self._control = collections.deque()
        self._cond = threading.Condition()
        self.peak_depth = 0
        self.dropped = 0

    def put_audio(self, frame: dict) -> list:
        dropped = []
        with self._cond:
            while len(self._audio) >= self.capacity:
                dropped.append(self._audio.popleft())
            self._audio.append(frame)
            self.dropped += len(dropped)
            self.peak_depth = max(self.peak_depth, len(self._audio))
            self._cond.notify()
        return dropped

    def put_control(self, frame: dict) -> None:
        with self._cond:
            self._control.append(frame)
            self._cond.notify()

    def get(self, timeout: float = 0.2):
        with self._cond:
            if not self._control and not self._audio:
                self._cond.wait(timeout)
            if self._control:
                return self._control.popleft()
            if self._audio:
                return self._audio.popleft()
            return None

    def discard_all(self) -> list:
        with self._cond:
            items = list(self._control) + list(self._audio)
            self._control.clear()
            self._audio.clear()
            return items

    def snapshot(self) -> dict:
        with self._cond:
            return {
                "depth": len(self._audio),
                "control_depth": len(self._control),
                "capacity_blocks": self.capacity,
                "backlog_ms": round(
                    sum(f.get("duration_ms", 0.0) for f in self._audio), 1),
                "peak_depth": self.peak_depth,
                "dropped": self.dropped,
            }


class _PipelineStats:
    """Per-session counters + per-block server-side timing history.

    All durations are server-monotonic milliseconds.  Client and server
    monotonic clocks are never subtracted from each other; the client
    measures its own round trip and the server reports only durations
    measured inside the server.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self.received = 0
        self.processed = 0
        self.sent = 0
        self.dropped_input = 0
        self.dropped_output = 0
        self.discarded_on_stop = 0
        self.inference_errors = 0
        self.send_errors = 0
        self.seq_gap_blocks = 0
        self.seq_duplicates = 0
        self.seq_out_of_order = 0
        self.overload_events = 0
        self._queue_wait_ms = collections.deque(maxlen=TIMING_HISTORY)
        self._inference_ms = collections.deque(maxlen=TIMING_HISTORY)
        self._output_wait_ms = collections.deque(maxlen=TIMING_HISTORY)
        self._send_ms = collections.deque(maxlen=TIMING_HISTORY)
        self._server_total_ms = collections.deque(maxlen=TIMING_HISTORY)
        self.last_block = None

    def record_block(self, timing: dict) -> None:
        with self._lock:
            self._queue_wait_ms.append(timing["queue_wait_ms"])
            self._inference_ms.append(timing["inference_ms"])
            self._output_wait_ms.append(timing["output_wait_ms"])
            self._send_ms.append(timing["send_ms"])
            self._server_total_ms.append(timing["server_total_ms"])
            self.last_block = dict(timing)

    def snapshot(self, input_q: _JobQueue, output_q: _OutQueue) -> dict:
        with self._lock:
            return {
                "received_blocks": self.received,
                "processed_blocks": self.processed,
                "sent_blocks": self.sent,
                "dropped_input_blocks": self.dropped_input,
                "dropped_output_blocks": self.dropped_output,
                "discarded_on_stop_blocks": self.discarded_on_stop,
                "inference_errors": self.inference_errors,
                "send_errors": self.send_errors,
                "seq_gap_blocks": self.seq_gap_blocks,
                "seq_duplicates": self.seq_duplicates,
                "seq_out_of_order": self.seq_out_of_order,
                "overload_events": self.overload_events,
                "input_queue": input_q.snapshot(),
                "output_queue": output_q.snapshot(),
                "queue_wait_ms": _summarise(self._queue_wait_ms),
                "inference_ms": _summarise(self._inference_ms),
                "output_wait_ms": _summarise(self._output_wait_ms),
                "send_ms": _summarise(self._send_ms),
                "server_total_ms": _summarise(self._server_total_ms),
                "last_block": self.last_block,
            }


def safe_model_filename(name: str) -> Optional[str]:
    """Return a safe basename for an uploaded model, or ``None``.

    Rejects path separators, traversal, hidden files and extensions the
    model scanner does not understand.
    """
    if not name or not isinstance(name, str):
        return None
    base = os.path.basename(name.strip())
    if base != name.strip() or base in ("", ".", "..") or base.startswith("."):
        return None
    if "/" in base or "\\" in base or "\x00" in base:
        return None
    if Path(base).suffix.lower() not in MODEL_EXTENSIONS:
        return None
    return base


def scan_models(models_dir: Path, current_model: Optional[str] = None) -> list:
    """List models in ``models_dir`` as protocol-ready dicts.

    A ``.pth`` file is a model; a same-stem ``.index`` is its retrieval
    index and is folded into the entry.  An unpaired ``.index`` is still
    listed (so the user can see/delete it) with state ``缺少.pth``.
    """
    models_dir.mkdir(parents=True, exist_ok=True)
    entries = {}
    # Recursive: local mode points models_dir at assets/weights,
    # whose models may live in subfolders.  Flat cloud dirs scan
    # exactly as before.
    paths = sorted(models_dir.rglob("*"),
                   key=lambda q: (len(q.parts), str(q)))
    indices_dir = models_dir.parent / "indices"
    if models_dir.name == "weights" and indices_dir.is_dir():
        paths += sorted(indices_dir.rglob("*.index"))
    for path in paths:
        if not path.is_file() or path.name.endswith(".part"):
            continue
        suffix = path.suffix.lower()
        if suffix not in MODEL_EXTENSIONS:
            continue
        stem = path.stem
        entry = entries.setdefault(
            stem,
            {
                "name": stem,
                "source": "云端",
                "size": 0,
                "state": "可用",
                "files": [],
                "has_index": False,
            },
        )
        entry["size"] += path.stat().st_size
        entry["files"].append(path.name)
        if suffix == ".index":
            entry["has_index"] = True
    result = []
    for stem, entry in sorted(entries.items()):
        has_pth = any(f.lower().endswith(".pth") for f in entry["files"])
        if not has_pth:
            entry["state"] = "缺少.pth"
        elif current_model and stem == current_model:
            entry["state"] = "已加载"
        result.append(entry)
    return result


def find_model_files(models_dir: Path, name: str):
    """Resolve a model name to (pth_path, index_path); either may be None.

    Flat first (cloud), then subfolders of models_dir (local
    assets/weights), with the same-stem .index also looked up in a
    sibling assets/indices tree."""
    stem = Path(os.path.basename(str(name))).stem
    pth = models_dir / f"{stem}.pth"
    if not pth.is_file():
        found = sorted(models_dir.rglob(f"{stem}.pth"),
                       key=lambda q: (len(q.parts), str(q)))
        pth = found[0] if found else pth
    index = models_dir / f"{stem}.index"
    if not index.is_file():
        search = [models_dir]
        if models_dir.name == "weights":
            search.append(models_dir.parent / "indices")
        for base in search:
            if base.is_dir():
                found = sorted(base.rglob(f"{stem}.index"),
                               key=lambda q: (len(q.parts), str(q)))
                if found:
                    index = found[0]
                    break
    return (pth if pth.is_file() else None, index if index.is_file() else None)


class _Upload:
    def __init__(self, filename: str, size: int, sha256: str, part_path: Path):
        self.filename = filename
        self.size = size
        self.sha256 = sha256.lower()
        self.part_path = part_path
        self.received = 0
        self.handle = open(part_path, "wb")

    def write(self, data: bytes) -> None:
        self.handle.write(data)
        self.received += len(data)

    def abort(self) -> None:
        try:
            self.handle.close()
        except OSError:
            pass
        try:
            self.part_path.unlink(missing_ok=True)
        except OSError:
            pass

    def finish(self, models_dir: Path):
        """Verify size + SHA-256 and atomically move into place.

        Returns ``(ok, message)``.
        """
        self.handle.close()
        if self.received != self.size:
            self.part_path.unlink(missing_ok=True)
            return False, f"大小不匹配: 收到 {self.received} 字节, 预期 {self.size} 字节"
        digest = hashlib.sha256()
        with open(self.part_path, "rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(block)
        if self.sha256 and not hmac.compare_digest(digest.hexdigest(), self.sha256):
            self.part_path.unlink(missing_ok=True)
            return False, "SHA-256 校验失败, 文件已丢弃"
        final = models_dir / self.filename
        os.replace(self.part_path, final)
        return True, f"上传完成: {self.filename} ({self.received} 字节)"


class RVCRequestHandler(socketserver.BaseRequestHandler):
    """One client connection = one realtime session (phase 1 pipeline).

    Three threads with strict roles:

    * receiver (this handler thread): TCP recv + protocol parse only.
      AUDIO_IN is enqueued and the loop immediately continues, so
      inference can never block network reception.
    * inference worker (one per session): consumes the bounded input
      queue in FIFO order; the single stateful engine instance is only
      ever operated by this thread (plus engine-internal locking for
      model switches routed through the same queue).
    * sender: sole socket writer; consumes the bounded output queue.
      A blocked TCP send stalls only this thread, never inference.
    """

    def setup(self) -> None:
        super().setup()
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.authenticated = False
        self.config: dict = {}
        self.current_model: Optional[str] = None
        self.upload: Optional[_Upload] = None
        self.audio_frames = 0
        self.last_inference_ms = 0.0
        self.last_output_sample_rate = DEFAULT_SAMPLE_RATE
        self.peer = f"{self.client_address[0]}:{self.client_address[1]}"
        # Phase-1 pipeline state.
        capacity = getattr(self.server, "audio_queue_blocks",
                           DEFAULT_AUDIO_QUEUE_BLOCKS)
        self._in_q = _JobQueue(capacity)
        self._out_q = _OutQueue(capacity)
        self._pipe = _PipelineStats()
        self._stop = threading.Event()
        self.session_id: Optional[int] = None
        self._last_seq: Optional[int] = None
        self._worker = threading.Thread(
            target=self._worker_loop, name=f"rvc-infer-{self.peer}",
            daemon=True)
        self._sender = threading.Thread(
            target=self._sender_loop, name=f"rvc-send-{self.peer}",
            daemon=True)
        self._worker.start()
        self._sender.start()

    # -- helpers -----------------------------------------------------------
    @property
    def server_cfg(self) -> "RVCServer":
        return self.server  # type: ignore[return-value]

    @property
    def _active(self) -> bool:
        """True while this session is the server's current session."""
        return (not self._stop.is_set()
                and self.session_id is not None
                and self.server_cfg.is_current_session(self))

    def send(self, msg_type: int, meta: Optional[dict] = None, binary: bytes = b"") -> None:
        """Enqueue a control frame; the sender thread owns the socket."""
        self._out_q.put_control({
            "kind": "control", "type": msg_type,
            "meta": meta or {}, "binary": binary,
        })

    def send_error(self, code: str, message: str) -> None:
        try:
            self.send(proto.ERROR, {"code": code, "message": message})
        except OSError:
            pass

    def send_models(self) -> None:
        self.send(
            proto.MODELS,
            {
                "models": scan_models(self.server_cfg.models_dir, self.current_model),
                "current_model": self.current_model,
            },
        )

    def _engine_status(self) -> Optional[dict]:
        status = getattr(self.server_cfg.engine, "status", None)
        if callable(status):
            try:
                return status()
            except Exception:  # noqa: BLE001 - status must never break I/O
                log.exception("engine status() failed")
        return None

    def send_stats(self, extra: Optional[dict] = None) -> None:
        meta = {
            "sample_rate": self.last_output_sample_rate,
            "inference_ms": self.last_inference_ms,
            "audio_frames": self.audio_frames,
            "current_model": self.current_model,
            "engine": getattr(self.server_cfg.engine, "name", "unknown"),
            "engine_status": self._engine_status(),
            "server_ts": time.time(),
            "session_id": self.session_id,
            "pipeline": self._pipe.snapshot(self._in_q, self._out_q),
        }
        if extra:
            meta.update(extra)
        self.send(proto.STATS, meta)

    # -- pipeline threads ----------------------------------------------------
    def _worker_loop(self) -> None:
        """Sole consumer of the input queue; sole engine operator."""
        while not self._stop.is_set():
            job = self._in_q.get(timeout=0.2)
            if job is None:
                continue
            if self._stop.is_set() or (
                    self.session_id is not None and not self._active):
                # Superseded / closing: old-session work must never run
                # into the new session's engine state.
                if job.get("kind") == "audio":
                    self._pipe.discarded_on_stop += 1
                continue
            if job.get("kind") == "control":
                try:
                    job["fn"]()
                except Exception:  # noqa: BLE001 - worker must survive
                    log.exception("control job failed (%s)", self.peer)
                continue
            self._process_audio_job(job)

    def _process_audio_job(self, job: dict) -> None:
        meta, binary = job["meta"], job["binary"]
        sample_rate = job["sample_rate"]
        infer_start = time.perf_counter()
        try:
            pcm_out, stats = run_engine(
                self.server_cfg.engine, binary, job["config"], sample_rate
            )
        except Exception as exc:
            self._pipe.inference_errors += 1
            log.exception("engine processing failed")
            self.send_error("engine_error", f"音频处理失败: {exc}")
            return
        infer_end = time.perf_counter()
        if self._stop.is_set() or not self._active:
            self._pipe.discarded_on_stop += 1
            return
        self.audio_frames += 1
        self._pipe.processed += 1
        self.last_inference_ms = float(stats.get("inference_ms", 0.0))
        try:
            out_rate = int(stats.get("sample_rate") or sample_rate)
        except (TypeError, ValueError):
            out_rate = sample_rate
        self.last_output_sample_rate = out_rate
        timing = {
            "seq": meta.get("seq"),
            "session_id": self.session_id,
            "queue_wait_ms": round(
                (infer_start - job["queue_enter_mono"]) * 1000.0, 3),
            "inference_ms": round(self.last_inference_ms, 3),
            "engine_wall_ms": round((infer_end - infer_start) * 1000.0, 3),
        }
        out_meta = {
            "seq": meta.get("seq"),
            "sample_rate": out_rate,
            "input_sample_rate": sample_rate,
            "channels": 1,
            "inference_ms": self.last_inference_ms,
            "server_ts": time.time(),
            "client_ts": meta.get("client_ts"),
            "session_id": self.session_id,
            "timing": timing,
        }
        # Forward engine stats the client already displays (input level
        # meter, articulation honesty) without changing their meaning.
        for key in ("input_rms_db", "gate_gain", "deesser_gain",
                    "articulation_enabled", "articulation_active"):
            if key in stats:
                out_meta[key] = stats[key]
        frame = {
            "kind": "audio", "type": proto.AUDIO_OUT, "meta": out_meta,
            "binary": pcm_out, "duration_ms": job["duration_ms"],
            "receive_mono": job["receive_mono"],
            "output_queue_enter_mono": time.perf_counter(),
            "timing": timing,
        }
        self.server_cfg.last_output_mono = time.perf_counter()
        dropped = self._out_q.put_audio(frame)
        if dropped:
            self._pipe.dropped_output += len(dropped)
            self._pipe.overload_events += 1
            log.warning(
                "output queue full (%s): dropped %d oldest block(s) "
                "seq=%s, sender/network is behind inference",
                self.peer, len(dropped),
                [d["meta"].get("seq") for d in dropped])
        if self.audio_frames % STATS_EVERY_N_FRAMES == 0:
            self.send_stats()

    def _sender_loop(self) -> None:
        """Sole socket writer; a blocked send stalls only this thread."""
        while not self._stop.is_set():
            frame = self._out_q.get(timeout=0.2)
            if frame is None:
                continue
            send_start = time.perf_counter()
            if frame.get("kind") == "audio":
                timing = frame["timing"]
                timing["output_wait_ms"] = round(
                    (send_start - frame["output_queue_enter_mono"]) * 1000.0,
                    3)
                frame["meta"]["timing"] = timing
            try:
                proto.send_message(self.request, frame["type"],
                                   frame["meta"], frame["binary"])
            except (OSError, proto.ProtocolError) as exc:
                self._pipe.send_errors += 1
                log.warning("send failed (%s): %s", self.peer, exc)
                self._shutdown_socket()
                return
            send_end = time.perf_counter()
            if frame.get("kind") == "audio":
                self._pipe.sent += 1
                timing = frame["timing"]
                self._pipe.record_block({
                    "seq": timing.get("seq"),
                    "queue_wait_ms": timing["queue_wait_ms"],
                    "inference_ms": timing["inference_ms"],
                    "output_wait_ms": timing["output_wait_ms"],
                    "send_ms": round((send_end - send_start) * 1000.0, 3),
                    "server_total_ms": round(
                        (send_end - frame["receive_mono"]) * 1000.0, 3),
                })

    def _shutdown_socket(self) -> None:
        try:
            self.request.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def supersede(self) -> None:
        """A newer authenticated session replaces this one."""
        log.info("session superseded: %s (session_id=%s)",
                 self.peer, self.session_id)
        self._stop.set()
        self._shutdown_socket()

    def _stop_pipeline(self) -> None:
        # Let the sender flush pending control frames first (e.g. the
        # auth_failed ERROR) instead of discarding them unsent.
        deadline = time.perf_counter() + 0.3
        while (time.perf_counter() < deadline
               and self._sender.is_alive()
               and self._out_q.snapshot()["control_depth"] > 0):
            time.sleep(0.005)
        self._stop.set()
        discarded = self._in_q.discard_all() + self._out_q.discard_all()
        audio_discarded = sum(1 for j in discarded
                              if j.get("kind") == "audio")
        if audio_discarded:
            self._pipe.discarded_on_stop += audio_discarded
            log.info("session %s closed, discarded %d queued block(s)",
                     self.peer, audio_discarded)
        self._shutdown_socket()
        for thread in (self._worker, self._sender):
            if thread is not threading.current_thread():
                thread.join(timeout=2.0)

    # -- main loop -----------------------------------------------------------
    def handle(self) -> None:
        log.info("connection from %s", self.peer)
        try:
            while True:
                frame = proto.recv_message(self.request)
                receive_mono = time.perf_counter()
                if frame is None:
                    break
                msg_type, meta, binary = frame
                if not self.dispatch(msg_type, meta, binary, receive_mono):
                    break
        except (proto.ProtocolError, ConnectionError, OSError) as exc:
            log.warning("connection %s ended: %s", self.peer, exc)
        finally:
            if self.upload is not None:
                self.upload.abort()
                self.upload = None
            self.server_cfg.unregister_session(self)
            self._stop_pipeline()
            log.info("connection closed: %s", self.peer)

    def dispatch(self, msg_type: int, meta: dict, binary: bytes,
                 receive_mono: Optional[float] = None) -> bool:
        """Handle one frame.  Returns False when the connection should close.

        Receiver-thread work only: parse + enqueue.  Inference and model
        switches run on the worker; socket writes run on the sender.
        """
        if msg_type == proto.HELLO:
            return self._on_hello(meta)
        if not self.authenticated:
            self.send_error("auth_required", "请先发送 HELLO 并通过令牌认证")
            return False

        if msg_type == proto.AUDIO_IN:
            return self._on_audio(meta, binary,
                                  receive_mono or time.perf_counter())
        if msg_type == proto.SET_MODEL:
            # FIFO control job: queued audio keeps the old model, audio
            # after the switch uses the new one; never concurrent with
            # inference on the stateful engine.
            self._in_q.put_control(
                {"kind": "control",
                 "fn": lambda m=dict(meta): self._do_set_model(m)})
            return True
        if msg_type == proto.MODEL_DELETE:
            self._in_q.put_control(
                {"kind": "control",
                 "fn": lambda m=dict(meta): self._do_model_delete(m)})
            return True
        handler = {
            proto.CONFIG: self._on_config,
            proto.PING: self._on_ping,
            proto.MODELS_REQ: lambda m, b: self.send_models() or True,
            proto.UPLOAD_BEGIN: self._on_upload_begin,
            proto.UPLOAD_CHUNK: self._on_upload_chunk,
            proto.UPLOAD_END: self._on_upload_end,
            proto.BYE: lambda m, b: False,
        }.get(msg_type)
        if handler is None:
            self.send_error(
                "unexpected_type", f"服务端不处理 {proto.describe(msg_type)} 消息"
            )
            return True
        return handler(meta, binary)

    # -- message handlers ----------------------------------------------------
    def _on_hello(self, meta: dict) -> bool:
        expected = self.server_cfg.token
        supplied = str(meta.get("token", ""))
        if expected and not hmac.compare_digest(supplied, expected):
            log.warning("auth failed from %s", self.peer)
            self.send_error("auth_failed", "令牌不正确")
            return False
        self.authenticated = True
        if isinstance(meta.get("config"), dict):
            self.config = dict(meta["config"])
        # One instance = one user = one active session.  Registering
        # supersedes any previous session (its queues are discarded,
        # its threads stop) and resets streaming state so reconnect
        # audio never concatenates onto the old session's context.
        self.session_id = self.server_cfg.register_session(self)
        # Reset as the worker's first FIFO job: it serialises against
        # any in-flight inference from the superseded session via the
        # engine lock, without delaying READY on the receiver thread.
        def _reset_stream():
            reset = getattr(self.server_cfg.engine, "reset_stream", None)
            if callable(reset):
                try:
                    reset()
                except Exception:  # noqa: BLE001 - never kill worker
                    log.exception("engine reset_stream failed")
        self._in_q.put_control({"kind": "control", "fn": _reset_stream})
        self.send(
            proto.READY,
            {
                "server_version": SERVER_VERSION,
                "protocol_version": proto.PROTOCOL_VERSION,
                "sample_rate": self.server_cfg.sample_rate,
                "channels": 1,
                "sample_format": "int16",
                "session_id": self.session_id,
                "engine": getattr(self.server_cfg.engine, "name", "unknown"),
                "engine_status": self._engine_status(),
                "models": scan_models(self.server_cfg.models_dir, self.current_model),
                "capabilities": [
                    "config", "models", "upload", "model_delete",
                    "audio_stream", "ping", "extensions",
                    "output_sample_rate",
                    "cloud_pipeline_v1", "block_timing",
                ],
            },
        )
        log.info("authenticated: %s (client=%s)", self.peer, meta.get("client", "?"))
        return True

    def _on_config(self, meta: dict, _binary: bytes) -> bool:
        config = meta.get("config") if isinstance(meta.get("config"), dict) else meta
        self.config = dict(config)
        # Shared live config: PC control session sets params, phone
        # audio session uses them in real time.
        self.server_cfg.shared_config.update(self.config)
        # Extension hook: config["extensions"] is stored and forwarded to
        # the engine untouched.  The 咬字 algorithm is intentionally not
        # implemented in this rebuild; this is its reserved entry point.
        log.debug("config updated from %s: %s", self.peer, sorted(self.config))
        self.send_stats({"config_applied": True, "config": self.config})
        return True

    def _on_ping(self, meta: dict, _binary: bytes) -> bool:
        last = max(getattr(self.server_cfg, "last_audio_mono", 0.0), getattr(self.server_cfg, "last_output_mono", 0.0))
        age = (time.perf_counter() - last) if last else None
        self.send(
            proto.PONG,
            {
                "id": meta.get("id"),
                "client_ts": meta.get("client_ts"),
                "server_ts": time.time(),
                "inference_ms": self.last_inference_ms,
                # True only while audio blocks are actually arriving
                # (0.26 s cadence); connected-but-idle and a killed
                # phone app both read False within ~2 s.
                "audio_active": age is not None and age <= 2.0,
                "last_audio_age_s": (round(age, 2)
                                     if age is not None else None),
            },
        )
        return True

    def _do_set_model(self, meta: dict) -> bool:
        """Worker-thread model switch (FIFO with audio jobs)."""
        name = str(meta.get("name", "")).strip()
        pth, index = find_model_files(self.server_cfg.models_dir, name)
        if pth is None:
            self.send(
                proto.MODEL_STATE,
                {"name": name, "ok": False, "state": "不存在",
                 "message": f"云端没有模型 {name} (.pth), 请先上传"},
            )
            return True
        try:
            set_model = getattr(self.server_cfg.engine, "set_model", None)
            if callable(set_model):
                set_model(str(pth), str(index) if index else None)
        except Exception as exc:  # engine-side load failure
            log.exception("engine set_model failed")
            self.send(
                proto.MODEL_STATE,
                {"name": name, "ok": False, "state": "加载失败", "message": str(exc)},
            )
            return True
        self.current_model = pth.stem
        engine_status = self._engine_status() or {}
        passthrough = engine_status.get("mode") not in (None, "rvc")
        self.send(
            proto.MODEL_STATE,
            {
                "name": self.current_model,
                "ok": True,
                # Never claim plain 已加载 when the pipeline failed to
                # load and audio will only be pitch-shifted.
                "state": "已加载 (直通假变声)" if passthrough else "已加载",
                "has_index": index is not None,
                "engine": getattr(self.server_cfg.engine, "name", "unknown"),
                "engine_status": engine_status,
                "message": (
                    f"已切换到模型 {self.current_model}, 但 RVC 引擎未加载, "
                    f"当前是直通假变声: {engine_status.get('reason', '')}"
                    if passthrough else
                    f"已切换到模型 {self.current_model}"),
            },
        )
        self.send_models()
        return True

    def _on_upload_begin(self, meta: dict, _binary: bytes) -> bool:
        if self.upload is not None:
            self.upload.abort()
            self.upload = None
        filename = safe_model_filename(str(meta.get("name", "")))
        try:
            size = int(meta.get("size", -1))
        except (TypeError, ValueError):
            size = -1
        sha256 = str(meta.get("sha256", ""))
        if filename is None:
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False,
                       "message": "文件名不合法: 只接受 .pth / .index 且不能包含路径"})
            return True
        if size < 0 or size > MAX_UPLOAD_SIZE:
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False, "name": filename,
                       "message": f"文件大小不合法: {size}"})
            return True
        self.server_cfg.models_dir.mkdir(parents=True, exist_ok=True)
        part_path = self.server_cfg.models_dir / f".{filename}.part"
        self.upload = _Upload(filename, size, sha256, part_path)
        self.send(proto.UPLOAD_STATE,
                  {"state": "ready", "ok": True, "name": filename,
                   "received": 0, "size": size})
        log.info("upload begin %s (%d bytes) from %s", filename, size, self.peer)
        return True

    def _on_upload_chunk(self, meta: dict, binary: bytes) -> bool:
        if self.upload is None:
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False, "message": "尚未开始上传 (缺少 UPLOAD_BEGIN)"})
            return True
        if self.upload.received + len(binary) > self.upload.size:
            name = self.upload.filename
            self.upload.abort()
            self.upload = None
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False, "name": name,
                       "message": "收到的数据超过声明大小, 上传已取消"})
            return True
        self.upload.write(binary)
        self.send(proto.UPLOAD_STATE,
                  {"state": "receiving", "ok": True, "name": self.upload.filename,
                   "received": self.upload.received, "size": self.upload.size})
        return True

    def _on_upload_end(self, meta: dict, _binary: bytes) -> bool:
        if self.upload is None:
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False, "message": "尚未开始上传 (缺少 UPLOAD_BEGIN)"})
            return True
        upload, self.upload = self.upload, None
        ok, message = upload.finish(self.server_cfg.models_dir)
        self.send(proto.UPLOAD_STATE,
                  {"state": "complete" if ok else "error", "ok": ok,
                   "name": upload.filename, "received": upload.received,
                   "size": upload.size, "message": message})
        log.info("upload end %s ok=%s: %s", upload.filename, ok, message)
        if ok:
            self.send_models()
        return True

    def _do_model_delete(self, meta: dict) -> bool:
        """Worker-thread model delete (FIFO with audio jobs)."""
        name = str(meta.get("name", "")).strip()
        pth, index = find_model_files(self.server_cfg.models_dir, name)
        if pth is None and index is None:
            self.send(proto.MODEL_STATE,
                      {"name": name, "ok": False, "state": "不存在",
                       "message": f"云端没有模型 {name}"})
            return True
        removed = []
        for path in (pth, index):
            if path is not None:
                path.unlink(missing_ok=True)
                removed.append(path.name)
        stem = Path(os.path.basename(name)).stem
        if self.current_model == stem:
            self.current_model = None
            set_model = getattr(self.server_cfg.engine, "set_model", None)
            if callable(set_model):
                try:
                    set_model(None, None)
                except Exception:
                    log.exception("engine set_model(None) failed")
        self.send(proto.MODEL_STATE,
                  {"name": stem, "ok": True, "state": "已删除",
                   "message": f"已删除 {', '.join(removed)}"})
        self.send_models()
        log.info("model deleted %s by %s", removed, self.peer)
        return True

    def _on_audio(self, meta: dict, binary: bytes,
                  receive_mono: float) -> bool:
        """Receiver thread: stamp, sequence-check, enqueue, return.

        Never waits for inference.  Config is snapshotted per block so
        a CONFIG arriving later cannot retroactively change queued
        blocks.  On a full input queue the oldest (stalest) audio job
        is dropped with counter + log + STATS visibility.
        """
        try:
            sample_rate = int(meta.get("sample_rate")
                              or self.server_cfg.sample_rate)
        except (TypeError, ValueError):
            sample_rate = self.server_cfg.sample_rate
        seq = meta.get("seq")
        if isinstance(seq, int):
            if self._last_seq is not None:
                if seq == self._last_seq:
                    self._pipe.seq_duplicates += 1
                elif seq < self._last_seq:
                    self._pipe.seq_out_of_order += 1
                elif seq > self._last_seq + 1:
                    self._pipe.seq_gap_blocks += seq - self._last_seq - 1
            self._last_seq = max(seq, self._last_seq or seq)
        self._pipe.received += 1
        self.server_cfg.last_audio_mono = receive_mono
        job = {
            "kind": "audio",
            "meta": dict(meta),
            "binary": binary,
            "config": {**self.config,
                       **self.server_cfg.shared_config},
            "sample_rate": sample_rate,
            "receive_mono": receive_mono,
            "queue_enter_mono": time.perf_counter(),
            "duration_ms": (len(binary) / 2.0 / sample_rate * 1000.0
                            if sample_rate > 0 else 0.0),
        }
        dropped = self._in_q.put_audio(job)
        if dropped:
            self._pipe.dropped_input += len(dropped)
            self._pipe.overload_events += 1
            log.warning(
                "input queue full (%s): dropped %d oldest block(s) "
                "seq=%s, inference is behind realtime; backlog is "
                "bounded instead of growing latency without limit",
                self.peer, len(dropped),
                [d["meta"].get("seq") for d in dropped])
        return True


class RVCServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address,
        token: str = "",
        models_dir: Path = Path("models"),
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        engine=None,
        audio_queue_blocks: int = DEFAULT_AUDIO_QUEUE_BLOCKS,
    ):
        self.token = token
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self.sample_rate = sample_rate
        self.engine = engine if engine is not None else create_engine()
        self.audio_queue_blocks = max(1, int(audio_queue_blocks))
        # Single active session (one user / one instance / one stream).
        self._session_lock = threading.Lock()
        self._session_generation = 0
        self._active_handler: Optional[RVCRequestHandler] = None
        self.shared_config: dict = {}
        # Last AUDIO_IN arrival (monotonic), any session. Lets a
        # control client tell "phone connected" apart from "phone
        # actually streaming" via PONG audio_active.
        self.last_audio_mono: float = 0.0
        self.last_output_mono: float = 0.0
        super().__init__(address, RVCRequestHandler)
        # Warm the engine's lazy pipeline import in the background so
        # the first realtime blocks are not queued behind a multi-
        # second import (the package ships no model, so SET_MODEL
        # cannot be relied on to happen before streaming).  Failure
        # is logged, never fatal: inference surfaces it per-block.
        preload = getattr(self.engine, "preload", None)
        if callable(preload):
            threading.Thread(target=self._preload_engine,
                             name="engine-preload", daemon=True).start()

    def _preload_engine(self) -> None:
        try:
            self.engine.preload()
            log.info("engine preload done")
        except Exception:
            log.exception("engine preload failed (will retry on "
                          "first use)")

    def register_session(self, handler: RVCRequestHandler) -> int:
        """Make ``handler`` the current session, superseding the old."""
        with self._session_lock:
            self._session_generation += 1
            generation = self._session_generation
            previous = self._active_handler
            self._active_handler = handler
        # Multi-session: PC control + phone audio coexist; a new
        # HELLO must not disconnect the phone (model switch).
        return generation

    def unregister_session(self, handler: RVCRequestHandler) -> None:
        with self._session_lock:
            if self._active_handler is handler:
                self._active_handler = None

    def is_current_session(self, handler: RVCRequestHandler) -> bool:
        return True


def create_server(
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    token: str = "",
    models_dir: Path = Path("models"),
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    engine=None,
    audio_queue_blocks: int = DEFAULT_AUDIO_QUEUE_BLOCKS,
) -> RVCServer:
    """Build (but do not start) a server; used by tests and main()."""
    return RVCServer((host, port), token=token, models_dir=models_dir,
                     sample_rate=sample_rate, engine=engine,
                     audio_queue_blocks=audio_queue_blocks)


def _read_token(args) -> str:
    if args.token:
        return args.token
    if args.token_file:
        path = Path(args.token_file)
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
        log.warning("token file %s not found", path)
    return os.environ.get("RVC_TOKEN", "").strip()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="RVCLink cloud server (clean-room rebuild)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (default 127.0.0.1; use an SSH tunnel, "
                             "or 0.0.0.0 only behind a firewall)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token", default="",
                        help="auth token (prefer --token-file; argv is visible in ps)")
    parser.add_argument("--token-file", default="",
                        help="file containing the auth token")
    parser.add_argument("--models-dir", default="models",
                        help="directory holding .pth/.index models")
    parser.add_argument("--sample-rate", type=int, default=DEFAULT_SAMPLE_RATE)
    parser.add_argument("--engine-module", default="",
                        help="'module:Class' or '/path/adapter.py:Class' inside your "
                             "RVC environment; default: NumPy passthrough")
    parser.add_argument("--rvc-package-root", default="",
                        help="root of a downloaded RVC package (or set "
                             "RVC_PACKAGE_ROOT); the package adapter lazily "
                             "loads its pipeline and falls back to "
                             "passthrough with a status reason")
    parser.add_argument("--audio-queue-blocks", type=int,
                        default=int(os.environ.get(
                            "RVC_AUDIO_QUEUE_BLOCKS",
                            DEFAULT_AUDIO_QUEUE_BLOCKS)),
                        help="bounded input/output queue capacity in "
                             "audio blocks (default 12; oldest dropped "
                             "with counters on sustained overload)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token = _read_token(args)
    if not token:
        log.warning("no token configured — any client that can reach the port "
                    "will be accepted. Set --token-file for real deployments.")
    engine = create_engine(args.engine_module or None,
                           package_root=args.rvc_package_root or None)
    server = create_server(
        host=args.host, port=args.port, token=token,
        models_dir=Path(args.models_dir), sample_rate=args.sample_rate,
        engine=engine, audio_queue_blocks=args.audio_queue_blocks,
    )
    log.info("RVCLink server %s listening on %s:%d, models=%s, engine=%s",
             SERVER_VERSION, args.host, args.port, args.models_dir,
             getattr(engine, "name", type(engine).__name__))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        server.shutdown()
        server.server_close()
        close = getattr(engine, "close", None)
        if callable(close):
            close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
