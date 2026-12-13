# Running 3DS UI scenarios

Use the [console setup instructions](../README.md#Set-up-the-remote) on a trusted isolated network. Input can start InputRedirection, which also opens the usual unauthenticated UDP port. Stop InputRedirection and the remote manually after the session. Closing the TCP connection only frees the client slot.

From the repository root, use Python 3.10+ for scenarios. JSON needs no packages. For YAML, install PyYAML in a virtual environment. The example presses DOWN twice, then UP twice. Run it in an app where those actions are appropriate.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'PyYAML>=6,<7'
python bridge/3ds run bridge/examples/navigation.yaml --check
python bridge/3ds run bridge/examples/navigation.yaml --out out/demo --rle
```

The check validates the entire file without loading credentials or connecting. Execution uses a single authenticated session and prints JSON with expanded step paths, transport, elapsed times and unique local PNG paths. Capture files go in a new temporary directory if you omit `--out`. A failure stops the run and reports an error on stderr. A missing reply can mean a command already ran. The client never replays input automatically.

## Compatible scenario steps

Use a top-level `steps` list, with optional string `name` and `description`. Each step may have a string `label`. All times are integer milliseconds.

| Example | Options and defaults |
| --- | --- |
| `{"press":["L","A"]}` | Simultaneous buttons. Also accepts a single name. `times=1`, `hold_ms=100`, `after_ms=150` after each press |
| `{"hold":"R"}` | `ms=1000`, `after_ms=150` |
| `{"tap":[160,120]}` | Touch at x 0–319, y 0–239. `hold_ms=80`, `after_ms=150` |
| `{"drag":[[100,100],[220,140]]}` | Continuous touch. `ms=400`, `after_ms=150`. Requires firmware with `drag=1` |
| `{"wait":500}` | Host delay from 0 to 600000 |
| `{"repeat":2,"steps":[{"press":"B"}]}` | Up to 16 levels and 10000 expanded steps per run |
| `{"screenshot":true}` | Combined PNG. Luma also accepts `{"screenshot":{"screen":"top"}}` with top, bot, bottom, topr (right eye in 3D), or both |

This subset follows Azahar input names and defaults. Use normal digital buttons including ZL and ZR. System buttons, memory access, emulator logs and save states are unavailable in scenarios. An acknowledgement confirms playback completed. Verify the app's reaction separately. Very short holds or gaps may fall between application frames.

## Local MCP server

Use Python 3.11+ and install the optional SDK with `python -m pip install -r bridge/requirements-mcp.txt`. Configure your MCP client to launch the virtual environment's absolute Python executable with the absolute path to `bridge/mcp_server.py` as its sole argument. Communication uses stdio. The server reads the same local config as the CLI.

- `console_info()` reports capabilities.
- `run_steps(steps=[{"press":"A"},{"screenshot":true}], batch=True, rle=True)` runs a validated list and returns local paths. Batch defaults to true, compression to false.
- `disconnect()` frees the connection immediately. Otherwise it expires after 60 seconds of inactivity.

Calls share one connection and execute serially. Only one TCP client can use the physical console at once.

## Protocol and performance

New capabilities are explicit INFO tokens. Older firmware keeps the existing SHOT and PAD commands. A scenario that needs an unavailable DRAG fails before sending any input.

- `batch=1` enables BATCH. A line contains one to six space-separated records of `hid,touch,ir,hold_ms,after_ms`. The first three fields are lowercase hex. The last two are decimal. Holds last 1–10000 ms, neutral delays 0–10000 ms. Total per command is at most 10000 ms. Longer scenarios split automatically. Explicit waits, drags and captures end a group. Use `--no-batch` to compare against individual PAD requests. Timings for a group measure the whole operation, including any excess host delay. Individual holds in a group are requested durations.
- `drag=1` enables `DRAG x1 y1 x2 y2 ms` with decimal coordinates and 1–10000 ms. The console interpolates touch positions and releases at the end.
- `rle=1` enables optional `--rle` for run and shot. SHOTR returns `OK width 240` followed by bottom-up blocks. Each starts with two little-endian 16-bit lengths for raw and transmitted bytes. Equal lengths indicate BGR24 pixels. Otherwise each four-byte record is a nonzero run count followed by one BGR triplet. The client doubles rows for 800-wide mode. Compression works best on flat colours. Detailed images may take longer due to smaller blocks and encoding overhead.

## Local verification

```sh
PYTHONPATH=bridge python -m unittest discover -s tests
make -C tests/firmware
```

Use the optional dependencies and a host C compiler for all tests. The loopback mock checks protocol behaviour only. To compare on hardware, run the same scenario with and without batching, then compare captures of a static app with and without compression. Check missed inputs, cancellation, visible screen contents and elapsed times separately on each model.

## Input modes on New 3DS

When INFO includes `hid_only=1`, a fresh `3ds input on` starts with just the
HID hook. Ordinary buttons, Circle Pad, tap and drag use this mode. Check
`3ds inputstate` for `hid_patch=1 ir_patch=0`. The console still starts the
standard UDP listener. Use `3ds input off` to stop it.

Sending a TCP ZL/ZR press or an off-centre C-Stick position enables IR until
you stop redirection. For UDP controllers using these inputs, start with
`3ds input full` or the normal Rosalina InputRedirection menu. A subsequent
`input on` keeps an existing full session active.

Stopping a full session can leave HOME scrolling on New 3DS, particularly
after a cold boot. Press and release physical ZL or ZR if this occurs. We
reproduced this on a New 3DS and confirmed recovery after ZL. The HID-only
path avoids installing or removing the IR hook.

## Diagnosing retained input

The cleanup revision adds `python bridge/3ds inputstate`. This read-only command
reports worker activity, installed HID/IR patches, local sampled input and remote
slots. Neutral remote values are hid=00000fff, touch=02000000,
circle=007ff7ff and ir=80800081. Native analog readings need interpretation using
the console's calibration. A successful command alone does not establish that the
app received a release.

Disabling now joins an existing worker and removes hooks even if the worker has
already marked itself inactive. Repeated enable/disable requests set the desired
patch state explicitly. Worker exit and TCP disconnect clear the remote state.
A TCP disconnect also clears any simultaneous UDP controller state until its next
packet. This revision has host regression coverage and a successful firmware build.
Physical verification of the reported downward movement is pending.

### Recording a native input transition

`diagnose_input.py` records JSONL snapshots of HOME's HID and IR shared rings.
It takes the HOME process ID and the two verified shared-memory addresses as
explicit arguments. These addresses are session-specific. Verify the process,
mapping permissions and ring formats before using it. Memory reads do not write
HOME's input buffers.

The default `--cycles 0` sends no activation commands. Choosing `--cycles 1`
through `3` deliberately enables and disables InputRedirection. Baseline,
active and disabled phases are logged on one TCP connection. An unexpected
IR direction in any captured entry prevents subsequent activations. Cleanup
verifies the worker and both patch indicators are off, reconnecting if needed.

Every snapshot stores all eight entries, raw bytes and request/receive times.
Network latency leaves gaps. Updated publication timestamps do not prove fresh
physical reads. A retained direction after OFF is reported as an unexpected
result, not silently counted as a passing cycle. See the local hardware reports
for the reproduced New 3DS IR shutdown behaviour.
