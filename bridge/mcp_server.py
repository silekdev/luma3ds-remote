"""Local stdio MCP transport for the same validated scenarios as '3ds run'."""
from contextlib import contextmanager
import tempfile
import threading
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from remote import Conn, load_cfg
from scenario import compile_scenario, run_scenario

server = MCPServer("luma3ds-remote")


class Session:
    """Serialize whole scenarios. Never replay a command after a lost reply."""

    def __init__(self):
        self.lock = threading.Lock()
        self.conn = None
        self.timer = None

    def _close(self, graceful=True):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.conn:
            self.conn.close(graceful=graceful)
            self.conn = None

    def close(self):
        with self.lock:
            self._close()

    def _expire(self):
        with self.lock:
            if self.timer is threading.current_thread():
                self._close()

    @contextmanager
    def acquire(self):
        with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            if self.conn is None:
                self.conn = Conn(load_cfg())
            try:
                yield self.conn
            except BaseException:
                self._close(graceful=False)
                raise
            # Rosalina serves one client. Let another one in after a quiet minute.
            self.timer = threading.Timer(60, self._expire)
            self.timer.daemon = True
            self.timer.start()


session = Session()


@server.tool()
def console_info() -> str:
    """Get screen and input capabilities from the locally configured 3DS."""
    try:
        with session.acquire() as conn:
            return conn.ok("INFO")[3:]
    except (OSError, ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc


@server.tool()
def run_steps(steps: list[dict[str, Any]], batch: bool = True, rle: bool = False) -> dict[str, Any]:
    """Run ordered press, hold, tap, drag, wait, repeat and screenshot steps on the 3DS.

    Durations are milliseconds. Example: [{"press":"A"},{"wait":300},{"screenshot":true}].
    Captures are saved in a new local temporary directory. Returns timings and paths.
    """
    try:
        plan = compile_scenario({"steps": steps})
        with session.acquire() as conn:
            out = tempfile.mkdtemp(prefix="3ds-mcp-") if any(s.screen for s in plan) else "."
            return run_scenario(plan, conn, out, batch=batch, rle=rle)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ToolError(str(exc)) from exc


@server.tool()
def disconnect() -> str:
    """Close the current TCP session to let another client connect."""
    session.close()
    return "Disconnected"


if __name__ == "__main__":
    try:
        server.run(transport="stdio")
    finally:
        session.close()
