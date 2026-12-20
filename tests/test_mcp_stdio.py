"""Exercise the public stdio entry point against a disposable Kanopy API."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

pytestmark = pytest.mark.skipif(
    sys.version_info < (3, 11), reason="MCP needs Python 3.11"
)
SRC = Path(__file__).resolve().parents[1] / "src"
ORG = "5e390b85-2cd6-4e2b-a3f9-12d28ea53997"


@pytest.mark.parametrize("explicit_org", [True, False])
def test_stdio_list_projects(tmp_path: Path, explicit_org: bool) -> None:
    import mcp

    key = "kpy_test_stdio_secret"
    requests = []

    class Projects(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((urlsplit(self.path), self.headers))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            if self.path == "/api/v1/auth/me":
                self.end_headers()
                self.wfile.write(json.dumps({"organization_id": ORG}).encode())
                return
            self.send_header("X-Total-Count", "2")
            self.end_headers()
            project = {
                "id": "38f18716-09fc-4b98-9541-98069865ef09",
                "organization_id": ORG,
                "name": "North",
                "internal_notes": "private-field",
            }
            self.wfile.write(json.dumps([project]).encode())

    async def query(port: int):
        server = mcp.StdioServerParameters(
            command=sys.executable,
            args=["-m", "kanopy.mcp"],
            env={
                "PYTHONPATH": str(SRC),
                "KANOPY_API_KEY": key,
                **({"KANOPY_ORGANIZATION_ID": ORG} if explicit_org else {}),
                "KANOPY_BASE_URL": f"http://127.0.0.1:{port}/api/v1",
            },
        )
        with (tmp_path / "stderr").open("w") as log:
            transport = mcp.stdio_client(server, errlog=log)
            async with mcp.Client(transport, read_timeout_seconds=15) as client:
                tools = await client.list_tools()
                assert {tool.name for tool in tools.tools} == {
                    "list_projects",
                    "list_jobs",
                    "get_job_status",
                    "summarize_inventory",
                    "query_trees",
                    "query_poles",
                    "query_spans",
                }
                for tool in tools.tools:
                    assert tool.annotations.read_only_hint
                    assert not tool.annotations.destructive_hint
                    assert not tool.input_schema["additionalProperties"]
                    assert (
                        not {"organization_id", "api_key", "base_url"}
                        & tool.input_schema["properties"].keys()
                    )
                return await client.call_tool("list_projects", {"limit": 1, "skip": 0})

    with HTTPServer(("127.0.0.1", 0), Projects) as api:
        thread = Thread(target=api.serve_forever, daemon=True)
        thread.start()
        try:
            result = asyncio.run(query(api.server_port))
        finally:
            api.shutdown()
            thread.join()

    if not explicit_org:
        identity, headers = requests.pop(0)
        assert identity.path == "/api/v1/auth/me"
        assert "X-Kanopy-Organization-Id" not in headers
    [(url, headers)] = requests
    assert url.path == "/api/v1/projects"
    assert parse_qs(url.query) == {"limit": ["1"], "skip": ["0"]}
    assert headers["Authorization"] == f"Bearer {key}"
    assert headers["X-Kanopy-Organization-Id"] == ORG
    assert not result.is_error
    assert result.structured_content["items"][0]["name"] == "North"
    assert result.structured_content["next_skip"] == 1
    output = result.model_dump_json() + (tmp_path / "stderr").read_text()
    assert key not in output
    assert "private-field" not in output


def test_stdio_requires_api_key() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "kanopy.mcp"],
        env={"PYTHONPATH": str(SRC), "KANOPY_ORGANIZATION_ID": ORG},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert "KANOPY_API_KEY" in result.stderr
    assert not result.stdout
