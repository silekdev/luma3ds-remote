"""End-to-end MCP handshake and tool calls, with no physical console."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

from mock_server import MockServer

SERVER = Path(__file__).resolve().parents[1] / "bridge" / "mcp_server.py"


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK missing")
class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_session(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        with tempfile.TemporaryDirectory() as home, MockServer() as mock:
            cfg = Path(home) / ".config/3ds-rc/config.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps(dict(ip="127.0.0.1", port=mock.port, password=mock.password)))
            params = StdioServerParameters(command=sys.executable, args=[str(SERVER)],
                                           env={"HOME": home, "USERPROFILE": home, "TMPDIR": home})
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                tools = await client.list_tools()
                self.assertEqual({t.name for t in tools.tools}, {"console_info", "run_steps", "disconnect"})
                invalid = await client.call_tool("run_steps", {"steps": [{"press": "POWER"}]})
                self.assertTrue(invalid.is_error)
                self.assertEqual(mock.connections, 0)
                await client.call_tool("console_info")
                result = await client.call_tool("run_steps", {"steps": [
                    {"press": "A", "hold_ms": 1, "after_ms": 0}, {"screenshot": True}
                ]})
                self.assertFalse(result.is_error, result.content)
                self.assertEqual(mock.connections, 1)
                self.assertIn("SHOT TOP", mock.commands)
                await client.call_tool("disconnect")
                await client.call_tool("console_info")
                self.assertEqual(mock.connections, 2)
