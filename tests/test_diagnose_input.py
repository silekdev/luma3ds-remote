"""Meaningful guards for a recorder that can enable real input hooks."""
import io
import itertools
import json
import struct
import unittest
from unittest.mock import patch

from diagnose_input import decode_ring, record


def ring(kind, tick, held=0):
    words = [0] * 48
    words[:5] = [tick, 0, tick-1, 0, 1]
    words[(6 if kind == "ir" else 10) + 4] = held
    return struct.pack("<48I", *words)


class FakeConn:
    def __init__(self, held=0, fail_off=False):
        self.commands = []
        self.held = held
        self.fail_off = fail_off
        self.enabled = False
        self.tick = 2
        self.closed = False

    def ok(self, cmd):
        if self.closed:
            raise OSError("closed")
        self.commands.append(cmd)
        if cmd == "APP":
            return "OK none"
        if cmd == "INPUT ON":
            self.enabled = True
        if cmd == "INPUT OFF":
            if self.fail_off:
                raise TimeoutError("lost reply")
            self.enabled = False
        if cmd == "INPUTSTATE":
            v = int(self.enabled)
            return f"OK enabled={v} hid_patch={v} ir_patch={v} batch=0"
        return "OK"

    def line(self):
        return "."

    def payload(self, cmd, max_size=None):
        self.tick += 1
        kind = "ir" if "10004000" in cmd else "hid"
        return ring(kind, self.tick, self.held if kind == "ir" else 0)

    def close(self, graceful=True):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class DiagnosticTests(unittest.TestCase):
    def execute(self, conn, **kw):
        stream = io.StringIO()
        with patch("diagnose_input.validate_mapping"), \
                patch("diagnose_input.time.monotonic", side_effect=itertools.count(0, .0001)), \
                patch("diagnose_input.time.sleep"):
            record(conn, stream, pid=15, hid_address=0x10000000,
                   ir_address=0x10004000, baseline=.005, active=.001,
                   disabled=.001, interval=0, **kw)
        return [json.loads(line) for line in stream.getvalue().splitlines()]

    def test_unexpected_ir_activation_is_detected_and_cleaned_up(self):
        conn = FakeConn()
        original = conn.ok
        conn.ok = lambda cmd: "OK hid_only=1" if cmd == "INFO" else original(cmd)
        with self.assertRaisesRegex(RuntimeError, "Unexpected IR patch"):
            self.execute(conn, cycles=1)
        self.assertFalse(conn.enabled)

    def test_bad_header_rejected(self):
        data = bytearray(ring("ir", 10))
        struct.pack_into("<I", data, 16, 8)
        with self.assertRaises(ValueError):
            decode_ring(data, "ir")
        with self.assertRaises(ValueError):
            decode_ring(data[:100], "hid")

    def test_initial_down_prevents_activation(self):
        conn = FakeConn(held=1 << 27)
        rows = self.execute(conn, cycles=3)
        self.assertNotIn("INPUT ON", conn.commands)
        self.assertTrue(rows[-1]["unexpected_input"])

    def test_cleanup_reconnects_after_lost_off_reply(self):
        original = FakeConn(fail_off=True)
        fresh = FakeConn()
        with patch("diagnose_input.Conn", return_value=fresh), patch("diagnose_input.load_cfg", return_value={}):
            # Trigger cleanup directly after ON via the first OFF failure.
            with self.assertRaises(TimeoutError):
                self.execute(original, cycles=1)
        self.assertTrue(original.closed)
        self.assertEqual(original.commands.count("INPUT OFF"), 1)
        self.assertIn("INPUT OFF", fresh.commands)
        self.assertIn("INPUTSTATE", fresh.commands)
        self.assertFalse(fresh.enabled)

    def test_baseline_network_error_does_not_reuse_dead_conn(self):
        conn = FakeConn()
        def fail_payload(cmd, max_size=None):
            if conn.tick >= 4:
                raise TimeoutError("dropped")
            conn.tick += 1
            kind = "ir" if "10004000" in cmd else "hid"
            return ring(kind, conn.tick)
        conn.payload = fail_payload
        with self.assertRaises(TimeoutError):
            self.execute(conn, cycles=0)
        self.assertEqual(conn.commands.count("INPUTSTATE"), 1)
