"""Validate and run Azahar-style input and capture scenarios on a console."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import struct
import tempfile
import time

from remote import BUTTONS, IR_BUTTONS, Pad, capture, pad_for_buttons, send_state, write_png


MAX_STEPS = 10000
MAX_REPEAT_DEPTH = 16
MAX_BATCH_RECORDS = 6
MAX_BATCH_MS = 10000
MAX_WAIT_MS = 600000
_KEEPALIVE_MS = 240000

_ACTIONS = {
    "wait": set(),
    "press": {"times", "hold_ms", "after_ms"},
    "hold": {"ms", "after_ms"},
    "tap": {"hold_ms", "after_ms"},
    "drag": {"ms", "after_ms"},
    "repeat": {"steps"},
    "screenshot": set(),
}
_DIRECTION_ALIASES = {"DRIGHT": "RIGHT", "DLEFT": "LEFT", "DUP": "UP", "DDOWN": "DOWN"}
_SCREENS = {"top", "bot", "topr", "both"}


@dataclass(frozen=True)
class Step:
    path: str
    action: str
    label: str | None = None
    buttons: tuple[str, ...] = ()
    touch: tuple[int, int] | None = None
    drag: tuple[tuple[int, int], tuple[int, int]] | None = None
    hold_ms: int = 0
    after_ms: int = 0
    wait_ms: int = 0
    screen: str | None = None


def _integer(value, field, minimum, maximum, where):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{where}: {field} must be an integer in {minimum}..{maximum}")
    return value


def _keys(mapping, allowed, where):
    extra = mapping.keys() - allowed
    if extra:
        fields = ", ".join(sorted(map(repr, extra)))
        raise ValueError(f"{where}: unsupported fields {fields}")


def _steps(value, where):
    if not isinstance(value, list) or not value:
        raise ValueError(f"{where}: steps must be a nonempty list")
    return value


def _button_names(value, where):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not value or not all(isinstance(name, str) for name in value):
        raise ValueError(f"{where}: provide a button name or a nonempty list of button names")
    names = []
    for name in value:
        upper = name.upper()
        canonical = _DIRECTION_ALIASES.get(upper, upper)
        if canonical not in BUTTONS and canonical not in IR_BUTTONS:
            raise ValueError(f"{where}: unsupported button {name!r}")
        names.append(canonical)
    return tuple(names)


def _touch_point(value, field, where):
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f"{where}: {field} requires [x, y]")
    x = _integer(value[0], f"{field} x", 0, 319, where)
    y = _integer(value[1], f"{field} y", 0, 239, where)
    return x, y


def _screen(value, where):
    if value is True:
        return "both"
    if not isinstance(value, dict):
        raise ValueError(f"{where}: screenshot must be true or a mapping with a screen field")
    _keys(value, {"screen"}, where)
    screen = value.get("screen")
    if screen == "bottom":
        screen = "bot"
    if not isinstance(screen, str) or screen not in _SCREENS:
        raise ValueError(f"{where}: screenshot screen must be top, bot, topr or both")
    return screen


def compile_scenario(document):
    """Validate the entire document and expand repeats before any console I/O."""
    if not isinstance(document, dict):
        raise ValueError("Scenario must be a mapping with a steps list")
    _keys(document, {"steps", "name", "description"}, "Scenario")
    for field in ("name", "description"):
        if field in document and not isinstance(document[field], str):
            raise ValueError(f"Scenario: {field} must be a string")
    plan = []

    def expand(items, prefix="", depth=0, inherited_label=None):
        for index, item in enumerate(items, 1):
            path = f"{prefix}{index}"
            where = f"Step {path}"
            if not isinstance(item, dict):
                raise ValueError(f"{where}: step must be a mapping")
            actions = item.keys() & _ACTIONS.keys()
            if len(actions) != 1:
                raise ValueError(f"{where}: expected one supported action ({', '.join(_ACTIONS)})")
            action = actions.pop()
            value = item[action]
            _keys(item, {action, "label"} | _ACTIONS[action], where)
            label = item.get("label", inherited_label)
            if "label" in item and not isinstance(label, str):
                raise ValueError(f"{where}: label must be a string")

            if action == "repeat":
                if depth >= MAX_REPEAT_DEPTH:
                    raise ValueError(f"{where}: repeats may nest at most {MAX_REPEAT_DEPTH} levels")
                count = _integer(value, "repeat", 1, MAX_STEPS, where)
                children = _steps(item.get("steps"), where)
                for iteration in range(1, count + 1):
                    expand(children, f"{path}[{iteration}].", depth + 1, label)
                continue

            count = _integer(item.get("times", 1), "times", 1, MAX_STEPS, where)
            if len(plan) + count > MAX_STEPS:
                raise ValueError(f"{where}: expanded scenario exceeds {MAX_STEPS} steps")
            fields = {}
            if action == "wait":
                fields["wait_ms"] = _integer(value, "wait", 0, MAX_WAIT_MS, where)
            elif action == "screenshot":
                fields["screen"] = _screen(value, where)
            else:
                if action == "tap":
                    fields["touch"] = _touch_point(value, "tap", where)
                elif action == "drag":
                    if not isinstance(value, list) or len(value) != 2:
                        raise ValueError(f"{where}: drag requires [[x1, y1], [x2, y2]]")
                    fields["drag"] = (_touch_point(value[0], "drag start", where),
                                      _touch_point(value[1], "drag end", where))
                else:
                    fields["buttons"] = _button_names(value, where)
                hold_option = "ms" if action in {"hold", "drag"} else "hold_ms"
                default_hold = {"press": 100, "hold": 1000, "tap": 80, "drag": 400}[action]
                fields["hold_ms"] = _integer(item.get(hold_option, default_hold), hold_option,
                                             1, MAX_BATCH_MS, where)
                fields["after_ms"] = _integer(item.get("after_ms", 150), "after_ms", 0, MAX_BATCH_MS, where)

            for iteration in range(1, count + 1):
                step_path = f"{path}[{iteration}]" if count > 1 else path
                plan.append(Step(step_path, action, label, **fields))

    expand(_steps(document.get("steps"), "Scenario"))
    return plan


def _unique_mapping(pairs):
    result = {}
    for key, value in pairs:
        if not isinstance(key, str):
            raise ValueError("mapping keys must be strings")
        if key in result:
            raise ValueError(f"duplicate field {key!r}")
        result[key] = value
    return result


def _load_yaml(source):
    try:
        import yaml
    except ImportError as exc:
        raise ValueError("YAML scenarios require PyYAML. Install it or use a .json scenario.") from exc

    class ScenarioLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            return _unique_mapping(self.construct_pairs(node, deep=deep))

    try:
        return yaml.load(source, Loader=ScenarioLoader)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML: {exc}") from exc


def load_scenario(path):
    path = Path(path).expanduser()
    source = path.read_text(encoding="utf-8-sig")
    try:
        if path.suffix.lower() in {".yaml", ".yml"}:
            document = _load_yaml(source)
        else:
            document = json.loads(source, object_pairs_hook=_unique_mapping)
    except RecursionError as exc:
        raise ValueError("Scenario document is nested too deeply") from exc
    return compile_scenario(document)


def _pad(step):
    if step.touch is None:
        return pad_for_buttons(step.buttons)
    pad = Pad()
    pad.touch = step.touch
    return pad


def _sleep(ms):
    if ms:
        time.sleep(ms / 1000)


def _wait(conn, ms, idle_ms):
    # Leave headroom below the server's 10-minute idle timeout.
    while idle_ms + ms > _KEEPALIVE_MS:
        segment = _KEEPALIVE_MS - idle_ms
        _sleep(segment)
        conn.ok("PING")
        ms -= segment
        idle_ms = 0
    _sleep(ms)
    return idle_ms + ms


def _elapsed_ms(start):
    return round((time.monotonic() - start) * 1000, 3)


def _capture(conn, output, step, rle):
    image = capture(conn, step.screen, rle=rle)
    with tempfile.NamedTemporaryFile(dir=output, prefix=f"step-{step.path}-{step.screen}-",
                                     suffix=".png", delete=False) as file:
        path = Path(file.name)
    try:
        write_png(path, *image)
    except (OSError, ValueError, struct.error):
        path.unlink(missing_ok=True)
        raise
    return {"screen": step.screen, "path": str(path)}


def _batch_end(plan, index):
    duration = 0
    end = index
    for step in plan[index:index + MAX_BATCH_RECORDS]:
        if not step.hold_ms or step.drag:
            break
        duration += step.hold_ms + step.after_ms
        if duration > MAX_BATCH_MS:
            break
        end += 1
    # A long hold plus its neutral delay may need a host delay after a solo record.
    return max(end, index + 1)


def _send_batch(conn, steps):
    records = []
    remaining_ms = 0
    for step in steps:
        hid, touch, _, ir, _ = struct.unpack("<IIIII", _pad(step).packet())
        after = min(step.after_ms, MAX_BATCH_MS - step.hold_ms)
        remaining_ms += step.after_ms - after
        records.append(f"{hid:x},{touch:x},{ir:x},{step.hold_ms},{after}")
    conn.ok("BATCH " + " ".join(records))
    _sleep(remaining_ms)
    return remaining_ms


def _step_report(step, result, duration_ms=None):
    report = {"path": step.path, "action": step.action, "status": "ok", "result": result}
    if step.label is not None:
        report["label"] = step.label
    if duration_ms is not None:
        report["duration_ms"] = duration_ms
    return report


def _input_result(step):
    return {"hold_ms": step.hold_ms, "after_ms": step.after_ms}


def run_scenario(plan, conn, out_dir, *, batch=True, rle=False):
    """Execute a compiled plan on one connection and return a JSON-compatible report."""
    start = time.monotonic()
    first_drag = next((step for step in plan if step.drag), None)
    has_pad = any(step.hold_ms and not step.drag for step in plan)
    capabilities = set(conn.ok("INFO").split()) if (has_pad and batch) or first_drag else set()
    if first_drag and "drag=1" not in capabilities:
        raise RuntimeError(f"Step {first_drag.path}: console does not advertise drag support (drag=1)")
    use_batch = has_pad and batch and "batch=1" in capabilities
    transport = ("batch" if use_batch else "pad") if has_pad else ("drag" if first_drag else "none")

    output = Path(out_dir).expanduser().resolve()
    if any(step.screen for step in plan):
        output.mkdir(parents=True, exist_ok=True)
    reports = []
    batches = []
    index = 0
    idle_ms = 0
    while index < len(plan):
        step = plan[index]
        batchable = use_batch and step.hold_ms and not step.drag
        end = _batch_end(plan, index) if batchable else index + 1
        where = f"Step {step.path}"
        if end > index + 1:
            where = f"Steps {step.path} through {plan[end - 1].path}"
        step_start = time.monotonic()
        try:
            if batchable:
                group = plan[index:end]
                idle_ms = _send_batch(conn, group)
                batches.append({"first_step": step.path, "last_step": group[-1].path,
                                "duration_ms": _elapsed_ms(step_start)})
                reports.extend(_step_report(member, _input_result(member)) for member in group)
            else:
                if step.drag:
                    (x1, y1), (x2, y2) = step.drag
                    conn.ok(f"DRAG {x1} {y1} {x2} {y2} {step.hold_ms}")
                    _sleep(step.after_ms)
                    idle_ms = step.after_ms
                    result = {"ms": step.hold_ms, "after_ms": step.after_ms}
                elif step.hold_ms:
                    send_state(conn, _pad(step), step.hold_ms)
                    _sleep(step.after_ms)
                    idle_ms = step.after_ms
                    result = _input_result(step)
                elif step.screen:
                    result = _capture(conn, output, step, rle)
                    idle_ms = 0
                else:
                    idle_ms = _wait(conn, step.wait_ms, idle_ms)
                    result = {"wait_ms": step.wait_ms}
                reports.append(_step_report(step, result, _elapsed_ms(step_start)))
        except (OSError, RuntimeError, ValueError, struct.error) as exc:
            raise RuntimeError(f"{where}: {exc}") from exc
        index = end

    return {"steps_executed": len(reports), "steps": reports, "transport": transport,
            "batches": batches, "duration_ms": _elapsed_ms(start)}
