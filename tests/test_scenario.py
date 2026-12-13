"""Validation, batching, and capture tests for console scenarios."""

from importlib.util import find_spec
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import call, patch

from mock_server import bmp
from scenario import MAX_STEPS, compile_scenario, load_scenario, run_scenario


class FakeConn:
    def __init__(self, info="OK batch=1", fail_command=None):
        self.info = info
        self.fail_command = fail_command
        self.commands = []

    def ok(self, command):
        self.commands.append(command)
        if command == "INFO":
            return self.info
        if self.fail_command and command.startswith(self.fail_command):
            raise RuntimeError("ERR rejected")
        return "OK"

    def payload(self, command):
        self.commands.append(command)
        width = 320 if command == "SHOT BOT" else 400
        return bmp(width, 240, (0, 0, 0))


class CompileTests(unittest.TestCase):
    def test_expands_nested_repeat_and_applies_azahar_defaults(self):
        plan = compile_scenario({"name": "shared", "description": "An Azahar scenario", "steps": [
            {"repeat": 2, "label": "navigation", "steps": [
                {"press": ["dup", "ZR"], "times": 2},
                {"repeat": 1, "steps": [{"tap": [319, 239], "label": "touch"}]},
            ]},
            {"hold": "B"},
        ]})
        self.assertEqual([step.path for step in plan], [
            "1[1].1[1]", "1[1].1[2]", "1[1].2[1].1", "1[2].1[1]", "1[2].1[2]", "1[2].2[1].1", "2",
        ])
        self.assertEqual((plan[0].buttons, plan[0].label), (("UP", "ZR"), "navigation"))
        self.assertEqual((plan[2].touch, plan[2].label), ((319, 239), "touch"))
        self.assertEqual([(step.hold_ms, step.after_ms) for step in (plan[0], plan[2], plan[-1])],
                         [(100, 150), (80, 150), (1000, 150)])

    def test_rejects_invalid_steps_with_nested_location(self):
        invalid = [
            {"press": "HOME"}, {"hold": "POWER"}, {"press": "A\nREBOOT"}, {"press": []},
            {"tap": [320, 239]}, {"tap": [0, False]}, {"press": "A", "hold_ms": 0},
            {"hold": "B", "ms": 10001}, {"tap": [0, 0], "after_ms": -1},
            {"press": "X", "times": True}, {"wait": float("nan")}, {"wait": -1},
            {"repeat": 0, "steps": [{"wait": 0}]}, {"repeat": 2, "steps": []},
            {"wait": 1, "press": "A"}, {"press": "A", "timeout": 1},
            {"drag": [[0, 0], [319, 240]]}, {"drag": [0, 1, 2, 3]},
            {"drag": [[1, 2], [3, 4]], "ms": 0}, {"drag": [[1, 2], [3, 4]], "hold_ms": 1},
            {"screenshot": {"backend": "rpc"}}, {"screenshot": {"screen": "../other"}},
            {"screenshot": False}, {"wait_log": "ready"},
        ]
        for step in invalid:
            with self.subTest(step=step), self.assertRaisesRegex(ValueError, r"Step 2\[1\]\.1:"):
                compile_scenario({"steps": [{"press": "A"}, {"repeat": 2, "steps": [step]}]})

    def test_bounds_expansion_and_recursive_aliases(self):
        with self.assertRaisesRegex(ValueError, "expanded scenario exceeds"):
            compile_scenario({"steps": [{"repeat": 2, "steps": [{"press": "A", "times": MAX_STEPS}]}]})
        loop = {"repeat": 1}
        loop["steps"] = [loop]
        with self.assertRaisesRegex(ValueError, "repeats may nest at most"):
            compile_scenario({"steps": [loop]})

    def test_json_duplicate_keys_fail(self):
        with tempfile.TemporaryDirectory() as output:
            path = Path(output) / "scenario.json"
            path.write_text('{"steps": [{"wait": 1, "wait": 2}]}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate field 'wait'"):
                load_scenario(path)

    @unittest.skipUnless(find_spec("yaml"), "PyYAML is optional")
    def test_yaml_uses_safe_loading_and_rejects_duplicates(self):
        with tempfile.TemporaryDirectory() as output:
            path = Path(output) / "scenario.yaml"
            path.write_text("name: shared\nsteps:\n  - press: [A, DDOWN]\n", encoding="utf-8")
            self.assertEqual(load_scenario(path)[0].buttons, ("A", "DOWN"))
            path.write_text("steps:\n  - wait: 0\n    wait: 1\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate field 'wait'"):
                load_scenario(path)
            path.write_text("steps: !!python/object/apply:builtins.str [x]\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Invalid YAML"):
                load_scenario(path)


class RunTests(unittest.TestCase):
    def execute(self, steps, conn, **options):
        output = tempfile.TemporaryDirectory()
        self.addCleanup(output.cleanup)
        result = run_scenario(compile_scenario({"steps": steps}), conn, output.name, **options)
        json.dumps(result)
        return result

    def test_batches_are_ordered_and_fenced_by_waits_and_captures(self):
        conn = FakeConn()
        steps = [
            {"press": ["DUP", "ZL"], "times": 7, "hold_ms": 1, "after_ms": 0},
            {"wait": 42}, {"tap": [160, 120], "hold_ms": 2, "after_ms": 3},
            {"screenshot": True}, {"screenshot": {"screen": "bottom"}},
        ]
        with patch("scenario.time.sleep") as sleep:
            result = self.execute(steps, conn)
        record = "fbf,2000000,80800481,1,0"
        self.assertEqual(conn.commands, [
            "INFO", "BATCH " + " ".join([record] * 6), "BATCH " + record,
            "BATCH fff,1800800,80800081,2,3", "SHOT TOP", "SHOT BOT", "SHOT BOT",
        ])
        sleep.assert_called_once_with(0.042)
        self.assertEqual(result["steps_executed"], 11)
        self.assertEqual(result["transport"], "batch")
        self.assertEqual([(batch["first_step"], batch["last_step"]) for batch in result["batches"]],
                         [("1[1]", "1[6]"), ("1[7]", "1[7]"), ("3", "3")])
        for step, dimensions in zip(result["steps"][-2:], ((400, 484), (320, 240))):
            png = Path(step["result"]["path"]).read_bytes()
            self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(struct.unpack_from(">II", png, 16), dimensions)

    def test_batches_respect_total_duration(self):
        conn = FakeConn()
        with patch("scenario.time.sleep") as sleep:
            self.execute([
                {"hold": "A", "ms": 4999, "after_ms": 1},
                {"hold": "B", "ms": 5000, "after_ms": 0},
                {"hold": "X", "ms": 9999, "after_ms": 81},
            ], conn)
        self.assertEqual(conn.commands, [
            "INFO", "BATCH ffe,2000000,80800081,4999,1 ffd,2000000,80800081,5000,0",
            "BATCH bff,2000000,80800081,9999,1",
        ])
        sleep.assert_called_once_with(0.080)

    def test_legacy_or_disabled_batch_uses_pad_and_host_delays(self):
        for info, batch in (("OK ver=3 other=batch=1", True), ("OK batch=1", False)):
            with self.subTest(info=info, batch=batch), patch("scenario.time.sleep") as sleep:
                conn = FakeConn(info)
                result = self.execute([{"press": "A", "hold_ms": 3, "after_ms": 4}, {"wait": 5}],
                                      conn, batch=batch)
                pad = "PAD ffe 2000000 7ff7ff 80800081 0 3"
                self.assertEqual(conn.commands, ["INFO", pad] if batch else [pad])
                self.assertEqual(sleep.call_args_list, [call(0.004), call(0.005)])
                self.assertEqual(result["transport"], "pad")

    def test_batch_failure_reports_range_without_retry(self):
        conn = FakeConn(fail_command="BATCH")
        with self.assertRaisesRegex(RuntimeError, r"Steps 1 through 2: ERR rejected"):
            self.execute([{"press": "A"}, {"press": "B"}, {"screenshot": True}], conn)
        self.assertEqual(conn.commands, [
            "INFO", "BATCH ffe,2000000,80800081,100,150 ffd,2000000,80800081,100,150",
        ])

    def test_long_consecutive_waits_keep_the_connection_alive(self):
        conn = FakeConn()
        with patch("scenario.time.sleep") as sleep:
            self.execute([{"wait": 120000}, {"wait": 380000}, {"press": "A"}], conn)
        self.assertEqual(sleep.call_args_list, [call(120), call(120), call(240), call(20)])
        self.assertEqual(conn.commands, ["INFO", "PING", "PING", "BATCH ffe,2000000,80800081,100,150"])

    def test_drag_fences_batches_and_uses_a_host_delay(self):
        conn = FakeConn("OK batch=1 drag=1")
        with patch("scenario.time.sleep") as sleep:
            result = self.execute([{"press": "A"}, {"drag": [[0, 0], [319, 239]]}, {"press": "B"}], conn)
        self.assertEqual(conn.commands, ["INFO", "BATCH ffe,2000000,80800081,100,150",
                                         "DRAG 0 0 319 239 400", "BATCH ffd,2000000,80800081,100,150"])
        sleep.assert_called_once_with(0.150)
        self.assertEqual(result["steps"][1]["result"], {"ms": 400, "after_ms": 150})

    def test_drag_requires_capability_before_any_execution_even_without_batches(self):
        steps = [{"press": "A"}, {"wait": 400}, {"drag": [[0, 0], [50, 20]], "ms": 31, "after_ms": 0}]
        conn = FakeConn("OK batch=1 other=drag=1")
        with patch("scenario.time.sleep") as sleep, self.assertRaisesRegex(RuntimeError, r"Step 3:.*drag=1"):
            self.execute(steps, conn, batch=False)
        self.assertEqual(conn.commands, ["INFO"])
        sleep.assert_not_called()

        conn = FakeConn("OK drag=1")
        result = self.execute(steps[-1:], conn, batch=False)
        self.assertEqual(conn.commands, ["INFO", "DRAG 0 0 50 20 31"])
        self.assertEqual(result["transport"], "drag")


if __name__ == "__main__":
    unittest.main()
