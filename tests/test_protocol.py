import socket
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from common import protocol as proto


class TestProtocol(unittest.TestCase):
    def test_type_constants_match_spec(self):
        expected = {
            "HELLO": 1, "READY": 2, "AUDIO_IN": 3, "AUDIO_OUT": 4,
            "CONFIG": 5, "STATS": 6, "PING": 7, "PONG": 8, "ERROR": 9,
            "BYE": 10, "MODELS_REQ": 11, "MODELS": 12, "SET_MODEL": 13,
            "MODEL_STATE": 14, "UPLOAD_BEGIN": 15, "UPLOAD_CHUNK": 16,
            "UPLOAD_END": 17, "UPLOAD_STATE": 18, "MODEL_DELETE": 19,
        }
        for name, value in expected.items():
            self.assertEqual(getattr(proto, f"TYPE_{name}"), value)

    def test_roundtrip_with_binary_and_unicode(self):
        meta = {"name": "模型A", "size": 3, "nested": {"ok": True}}
        binary = b"\x00\x01\x02\xff" * 100
        frame = proto.encode_frame(proto.UPLOAD_CHUNK, meta, binary)
        left, right = socket.socketpair()
        try:
            # Send in awkward pieces to exercise recv_exact.
            left.sendall(frame[:3])
            left.sendall(frame[3:11])
            left.sendall(frame[11:])
            msg_type, got_meta, got_binary = proto.recv_message(right)
        finally:
            left.close()
            right.close()
        self.assertEqual(msg_type, proto.UPLOAD_CHUNK)
        self.assertEqual(got_meta, meta)
        self.assertEqual(got_binary, binary)

    def test_empty_meta_and_binary(self):
        left, right = socket.socketpair()
        try:
            proto.send_message(left, proto.PING)
            self.assertEqual(proto.recv_message(right), (proto.PING, {}, b""))
        finally:
            left.close()
            right.close()

    def test_clean_eof_returns_none(self):
        left, right = socket.socketpair()
        left.close()
        try:
            self.assertIsNone(proto.recv_message(right))
        finally:
            right.close()

    def test_truncated_frame_raises(self):
        left, right = socket.socketpair()
        frame = proto.encode_frame(proto.AUDIO_IN, {"seq": 1}, b"x" * 100)
        left.sendall(frame[:10])
        left.close()
        try:
            with self.assertRaises(proto.ProtocolError):
                proto.recv_message(right)
        finally:
            right.close()

    def test_unknown_type_rejected(self):
        with self.assertRaises(proto.ProtocolError):
            proto.encode_frame(99, {})
        left, right = socket.socketpair()
        try:
            left.sendall((4).to_bytes(4, "big") + bytes([99]) + b"\x00\x00\x00\x00")
            with self.assertRaises(proto.ProtocolError):
                proto.recv_message(right)
        finally:
            left.close()
            right.close()

    def test_oversize_frame_rejected(self):
        left, right = socket.socketpair()
        try:
            left.sendall((proto.MAX_FRAME_SIZE + 1).to_bytes(4, "big")
                         + bytes([proto.AUDIO_IN]))
            with self.assertRaises(proto.ProtocolError):
                proto.recv_message(right)
        finally:
            left.close()
            right.close()

    def test_payload_codec(self):
        payload = proto.encode_payload({"a": 1}, b"bin")
        meta, binary = proto.decode_payload(payload)
        self.assertEqual((meta, binary), ({"a": 1}, b"bin"))
        with self.assertRaises(proto.ProtocolError):
            proto.decode_payload(b"\x00\x00")


if __name__ == "__main__":
    unittest.main()
