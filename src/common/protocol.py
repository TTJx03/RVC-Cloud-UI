"""RVCLink clean-room wire protocol.

Framing design (documented in analysis/protocol.md)
----------------------------------------------------
Every message is one frame::

    +----------------+----------------+-------------------------------+
    | length (4B BE) | type (1B)      | payload (``length`` bytes)    |
    +----------------+----------------+-------------------------------+

``length`` counts only the payload bytes that follow the type byte.
The payload is uniform for every message type::

    +------------------+----------------------+---------------------+
    | json_len (4B BE) | JSON header (UTF-8)  | binary tail         |
    +------------------+----------------------+---------------------+

The JSON header is always an object (possibly empty).  The binary tail
carries raw bytes where a message needs them (int16 PCM for AUDIO_*,
file bytes for UPLOAD_CHUNK) and is empty otherwise.

The numeric type constants below are exactly the values given in the
user's written specification.  The framing itself is our own documented
design: the original payload was intentionally encrypted and was not
decrypted, parsed, or copied for this rebuild.
"""

from __future__ import annotations

import json
import socket
import struct
from typing import Any, Optional, Tuple

# --- Message types (values fixed by the specification) --------------------
TYPE_HELLO = 1
TYPE_READY = 2
TYPE_AUDIO_IN = 3
TYPE_AUDIO_OUT = 4
TYPE_CONFIG = 5
TYPE_STATS = 6
TYPE_PING = 7
TYPE_PONG = 8
TYPE_ERROR = 9
TYPE_BYE = 10
TYPE_MODELS_REQ = 11
TYPE_MODELS = 12
TYPE_SET_MODEL = 13
TYPE_MODEL_STATE = 14
TYPE_UPLOAD_BEGIN = 15
TYPE_UPLOAD_CHUNK = 16
TYPE_UPLOAD_END = 17
TYPE_UPLOAD_STATE = 18
TYPE_MODEL_DELETE = 19

# Short aliases, convenient in client/server code.
HELLO = TYPE_HELLO
READY = TYPE_READY
AUDIO_IN = TYPE_AUDIO_IN
AUDIO_OUT = TYPE_AUDIO_OUT
CONFIG = TYPE_CONFIG
STATS = TYPE_STATS
PING = TYPE_PING
PONG = TYPE_PONG
ERROR = TYPE_ERROR
BYE = TYPE_BYE
MODELS_REQ = TYPE_MODELS_REQ
MODELS = TYPE_MODELS
SET_MODEL = TYPE_SET_MODEL
MODEL_STATE = TYPE_MODEL_STATE
UPLOAD_BEGIN = TYPE_UPLOAD_BEGIN
UPLOAD_CHUNK = TYPE_UPLOAD_CHUNK
UPLOAD_END = TYPE_UPLOAD_END
UPLOAD_STATE = TYPE_UPLOAD_STATE
MODEL_DELETE = TYPE_MODEL_DELETE

TYPE_NAMES = {
    TYPE_HELLO: "HELLO",
    TYPE_READY: "READY",
    TYPE_AUDIO_IN: "AUDIO_IN",
    TYPE_AUDIO_OUT: "AUDIO_OUT",
    TYPE_CONFIG: "CONFIG",
    TYPE_STATS: "STATS",
    TYPE_PING: "PING",
    TYPE_PONG: "PONG",
    TYPE_ERROR: "ERROR",
    TYPE_BYE: "BYE",
    TYPE_MODELS_REQ: "MODELS_REQ",
    TYPE_MODELS: "MODELS",
    TYPE_SET_MODEL: "SET_MODEL",
    TYPE_MODEL_STATE: "MODEL_STATE",
    TYPE_UPLOAD_BEGIN: "UPLOAD_BEGIN",
    TYPE_UPLOAD_CHUNK: "UPLOAD_CHUNK",
    TYPE_UPLOAD_END: "UPLOAD_END",
    TYPE_UPLOAD_STATE: "UPLOAD_STATE",
    TYPE_MODEL_DELETE: "MODEL_DELETE",
}

VALID_TYPES = frozenset(TYPE_NAMES)

PROTOCOL_VERSION = 1

# --- Limits ---------------------------------------------------------------
# A frame must hold an upload chunk (client uses 256 KiB) or an audio
# block, never a whole model file.  16 MiB is generous headroom while
# still bounding memory use per connection.
MAX_FRAME_SIZE = 16 * 1024 * 1024
MAX_JSON_SIZE = 1024 * 1024
MIN_PAYLOAD_SIZE = 4  # the json_len prefix itself

_FRAME_HEADER = struct.Struct(">IB")   # payload length + message type
_JSON_LEN = struct.Struct(">I")


class ProtocolError(Exception):
    """Raised when a peer sends bytes that do not form a valid frame."""


def encode_payload(meta: Optional[dict] = None, binary: bytes = b"") -> bytes:
    """Encode the uniform payload: JSON header + optional binary tail."""
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        raise ProtocolError("message metadata must be a dict")
    if binary is None:
        binary = b""
    if not isinstance(binary, (bytes, bytearray, memoryview)):
        raise ProtocolError("binary tail must be bytes-like")
    header = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(header) > MAX_JSON_SIZE:
        raise ProtocolError(f"JSON header too large: {len(header)} bytes")
    payload = _JSON_LEN.pack(len(header)) + header + bytes(binary)
    if len(payload) > MAX_FRAME_SIZE:
        raise ProtocolError(f"frame too large: {len(payload)} bytes (max {MAX_FRAME_SIZE})")
    return payload


def decode_payload(payload: bytes) -> Tuple[dict, bytes]:
    """Decode a uniform payload into ``(meta, binary)``."""
    if len(payload) < MIN_PAYLOAD_SIZE:
        raise ProtocolError("payload shorter than JSON length prefix")
    (json_len,) = _JSON_LEN.unpack_from(payload, 0)
    if json_len > MAX_JSON_SIZE:
        raise ProtocolError(f"JSON header too large: {json_len} bytes")
    end = MIN_PAYLOAD_SIZE + json_len
    if end > len(payload):
        raise ProtocolError("JSON header length exceeds payload")
    try:
        meta = json.loads(payload[MIN_PAYLOAD_SIZE:end].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"invalid JSON header: {exc}") from exc
    if not isinstance(meta, dict):
        raise ProtocolError("JSON header must be an object")
    return meta, bytes(payload[end:])


def encode_frame(msg_type: int, meta: Optional[dict] = None, binary: bytes = b"") -> bytes:
    """Encode one complete frame ready to write to a socket."""
    if msg_type not in VALID_TYPES:
        raise ProtocolError(f"unknown message type: {msg_type!r}")
    payload = encode_payload(meta, binary)
    return _FRAME_HEADER.pack(len(payload), msg_type) + payload


def recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    """Read exactly ``n`` bytes.

    Returns ``None`` only on a clean EOF before the first byte; a partial
    read followed by EOF is a :class:`ProtocolError`, because it means a
    frame was truncated mid-stream.
    """
    if n < 0:
        raise ValueError("n must be >= 0")
    if n == 0:
        return b""
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            if not chunks:
                return None
            raise ProtocolError(
                f"connection closed mid-frame ({n - remaining}/{n} bytes read)"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_message(
    sock: socket.socket,
    msg_type: int,
    meta: Optional[dict] = None,
    binary: bytes = b"",
) -> None:
    """Encode and send one frame.  Caller serialises concurrent sends."""
    sock.sendall(encode_frame(msg_type, meta, binary))


def recv_message(sock: socket.socket) -> Optional[Tuple[int, dict, bytes]]:
    """Receive one frame.

    Returns ``(msg_type, meta, binary)``, or ``None`` when the peer
    closed the connection cleanly between frames.
    """
    header = recv_exact(sock, _FRAME_HEADER.size)
    if header is None:
        return None
    length, msg_type = _FRAME_HEADER.unpack(header)
    if msg_type not in VALID_TYPES:
        raise ProtocolError(f"unknown message type: {msg_type}")
    if length < MIN_PAYLOAD_SIZE:
        raise ProtocolError(f"frame payload too small: {length}")
    if length > MAX_FRAME_SIZE:
        raise ProtocolError(f"frame payload too large: {length} (max {MAX_FRAME_SIZE})")
    payload = recv_exact(sock, length)
    if payload is None:
        raise ProtocolError("connection closed before frame payload")
    meta, binary = decode_payload(payload)
    return msg_type, meta, binary


def describe(msg_type: int) -> str:
    """Human-readable name for a message type (for logs)."""
    return TYPE_NAMES.get(msg_type, f"UNKNOWN({msg_type})")


__all__ = [
    "TYPE_HELLO", "TYPE_READY", "TYPE_AUDIO_IN", "TYPE_AUDIO_OUT",
    "TYPE_CONFIG", "TYPE_STATS", "TYPE_PING", "TYPE_PONG", "TYPE_ERROR",
    "TYPE_BYE", "TYPE_MODELS_REQ", "TYPE_MODELS", "TYPE_SET_MODEL",
    "TYPE_MODEL_STATE", "TYPE_UPLOAD_BEGIN", "TYPE_UPLOAD_CHUNK",
    "TYPE_UPLOAD_END", "TYPE_UPLOAD_STATE", "TYPE_MODEL_DELETE",
    "HELLO", "READY", "AUDIO_IN", "AUDIO_OUT", "CONFIG", "STATS", "PING",
    "PONG", "ERROR", "BYE", "MODELS_REQ", "MODELS", "SET_MODEL",
    "MODEL_STATE", "UPLOAD_BEGIN", "UPLOAD_CHUNK", "UPLOAD_END",
    "UPLOAD_STATE", "MODEL_DELETE",
    "TYPE_NAMES", "VALID_TYPES", "PROTOCOL_VERSION",
    "MAX_FRAME_SIZE", "MAX_JSON_SIZE",
    "ProtocolError", "encode_payload", "decode_payload", "encode_frame",
    "recv_exact", "send_message", "recv_message", "describe",
]
