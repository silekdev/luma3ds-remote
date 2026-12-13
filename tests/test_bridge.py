"""Loopback integration tests for the bridge CLI and wire protocol."""
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import unittest

from mock_server import MockServer


CLI = Path(__file__).resolve().parents[1] / "bridge" / "3ds"


class BridgeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def configure(self, server):
        config = self.home / ".config" / "3ds-rc" / "config.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"ip": "127.0.0.1", "password": "testpw", "port": server.port}))

    def cli(self, *args):
        env = dict(os.environ, HOME=str(self.home))
        return subprocess.run([sys.executable, str(CLI), *map(str, args)], env=env,
                              capture_output=True, text=True, timeout=15)

    def test_wire_batch_validation_and_pad(self):
        with MockServer() as server, socket.create_connection(("127.0.0.1", server.port)) as sock:
            stream = sock.makefile("rb")
            def command(text):
                sock.sendall((text + "\n").encode())
                return stream.readline().decode().strip()
            self.assertTrue(command("AUTH testpw").startswith("OK"))
            self.assertIn("batch=1", command("INFO"))
            self.assertEqual(command("PAD ffe 2000000 7ff7ff 80800081 0 1"), "OK")
            self.assertEqual(command("BATCH ffe,2000000,80800081,1,0"), "OK")
            for bad in ("", "fff,2000000,80800081,0,0",
                        "fff,2000000,80800081,1,10000",
                        "FFF,2000000,80800081,1,0",
                        "1000,2000000,80800081,1,0",
                        "fff,3000000,80800081,1,0",
                        "fff,2000000,80800181,1,0",
                        " ".join(["fff,2000000,80800081,1,0"] * 7)):
                self.assertTrue(command("BATCH " + bad).startswith("ERR"), bad)

    def test_file_paths_cannot_escape_root(self):
        with MockServer() as server:
            outside = self.home / "secret"
            outside.write_text("secret")
            (Path(server.root) / "link").symlink_to(outside)
            for path in ("../secret", "link"):
                with self.subTest(path=path), socket.create_connection(("127.0.0.1", server.port)) as sock:
                    stream = sock.makefile("rb")
                    sock.sendall(b"AUTH testpw\n")
                    self.assertTrue(stream.readline().startswith(b"OK"))
                    sock.sendall(("GET " + path + "\n").encode())
                    self.assertTrue(stream.readline().startswith(b"ERR"))

    def run_script(self, server, steps, *options):
        self.configure(server)
        script = self.home / "script.json"
        script.write_text(json.dumps({"steps": steps}))
        return self.cli("run", script, "--out", self.home / "shots", *options)

    def test_offline_preflight_and_drag(self):
        steps = [{"press": "A", "hold_ms": 1, "after_ms": 0},
                 {"drag": [[100, 100], [220, 140]], "ms": 500, "after_ms": 0}]
        with MockServer(drag=False) as server:
            checked = self.run_script(server, steps, "--check")
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(server.connections, 0)
            rejected = self.run_script(server, steps)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertFalse(any(c.startswith(("PAD ", "BATCH ", "DRAG ")) for c in server.commands))
        with MockServer() as server:
            result = self.run_script(server, steps)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("DRAG 100 100 220 140 500", server.commands)

    def test_runner_batches_and_screenshot(self):
        steps = [{"press": ["A"], "times": 7, "hold_ms": 1, "after_ms": 0},
                 {"wait": 0}, {"repeat": 2, "steps": [{"tap": [160, 120], "hold_ms": 1, "after_ms": 0}]},
                 {"screenshot": True}]
        with MockServer() as server:
            result = self.run_script(server, steps)
            self.assertEqual(result.returncode, 0, result.stderr)
            output = json.loads(result.stdout)
            self.assertEqual(output["steps_executed"], 11)
            self.assertEqual(output["transport"], "batch")
            self.assertEqual(server.connections, 1)
            batches = [c for c in server.commands if c.startswith("BATCH ")]
            self.assertGreaterEqual(len(batches), 3)
            self.assertTrue(all(1 <= len(c.split()) - 1 <= 6 for c in batches))
            self.assertFalse(any(c.startswith("PAD ") for c in server.commands))
            self.assertIn("SHOT TOP", server.commands)
            self.assertIn("SHOT BOT", server.commands)
            shot = Path(output["steps"][-1]["result"]["path"])
            self.assertTrue(shot.is_file())
            self.assertEqual(shot.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_runner_falls_back_to_pad(self):
        for capability, options in ((False, ()), (True, ("--no-batch",))):
            with self.subTest(capability=capability, options=options), MockServer(batch=capability) as server:
                result = self.run_script(server, [{"press": ["A"], "hold_ms": 1, "after_ms": 0}], *options)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["transport"], "pad")
                self.assertEqual(server.connections, 1)
                self.assertEqual(len([c for c in server.commands if c.startswith("PAD ")]), 1)
                self.assertFalse(any(c.startswith("BATCH ") for c in server.commands))

    def test_runner_reports_server_failure(self):
        with MockServer(fail_command="BATCH") as server:
            result = self.run_script(server, [{"press": ["A"], "hold_ms": 1, "after_ms": 0}])
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("error", json.loads(result.stderr))

    def test_shotr_topr_chunks(self):
        with MockServer(rle=True) as server, socket.create_connection(("127.0.0.1", server.port)) as sock:
            stream = sock.makefile("rb")
            sock.sendall(b"AUTH testpw\nSHOTR TOPR\n")
            self.assertTrue(stream.readline().startswith(b"OK"))
            self.assertEqual(stream.readline(), b"OK 400 240\n")
            rows = 0
            compressed = uncompressed = 0
            while rows < 240:
                raw_size, wire_size = struct.unpack("<HH", stream.read(4))
                self.assertIn(raw_size, (1200, 2400, 3600))
                rows += raw_size // 1200
                wire = stream.read(wire_size)
                if raw_size == wire_size:
                    decoded = wire
                    uncompressed += 1
                else:
                    self.assertEqual(wire_size % 4, 0)
                    decoded = b"".join(wire[i + 1:i + 4] * wire[i]
                                       for i in range(0, wire_size, 4))
                    compressed += 1
                self.assertEqual(decoded, bytes((255, 0, 0)) * (raw_size // 3))
            self.assertEqual(rows, 240)
            self.assertGreater(compressed, 0)
            self.assertGreater(uncompressed, 0)

    def test_optional_rle_screenshot_matches_legacy(self):
        for supported in (True, False):
            with self.subTest(supported=supported), MockServer(rle=supported) as server:
                self.configure(server)
                legacy = self.home / "legacy.png"
                compressed = self.home / "compressed.png"
                result = self.cli("shot", "both", "-o", legacy)
                self.assertEqual(result.returncode, 0, result.stderr)
                server.commands.clear()
                result = self.cli("shot", "both", "--rle", "-o", compressed)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(legacy.read_bytes(), compressed.read_bytes())
                shotr = [command for command in server.commands if command.startswith("SHOTR ")]
                self.assertEqual(shotr, ["SHOTR TOP", "SHOTR BOT"] if supported else [])
                if not supported:
                    self.assertIn("SHOT TOP", server.commands)
                    self.assertIn("SHOT BOT", server.commands)

    def test_legacy_ping_and_press(self):
        with MockServer() as server:
            self.configure(server)
            ping = self.cli("ping")
            self.assertEqual(ping.returncode, 0, ping.stderr)
            self.assertIn("pong", ping.stdout)
            press = self.cli("press", "A", "--hold", "1")
            self.assertEqual(press.returncode, 0, press.stderr)
            self.assertEqual(server.connections, 2)
            self.assertTrue(any(c.startswith("PAD ffe ") for c in server.commands))


if __name__ == "__main__":
    unittest.main()
