"""Exercise the worker and MCP HTTP server on an isolated loopback port."""

import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from textwrap import dedent
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from video_manager.config import Config, TASK_NAMES
from video_manager.events import child_event
from video_manager.operations import OperationError, http_status
from video_manager.supervisor import is_listening


def wait_for_mcp(config: Config, timeout: float = 25) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if (
            http_status(config.local_url + "/mcp", local=True, initialize=True, timeout=2) == 401
            and http_status(config.local_url + "/.well-known/oauth-protected-resource/mcp", local=True, timeout=2) == 200
        ):
            return
        time.sleep(0.5)
    raise OperationError("MCP 重启后未恢复 OAuth 保护端点。")


class ServiceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell")
    def test_task_status_windows_powershell(self):
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = dedent(r"""
            $ErrorActionPreference = 'Stop'
            function Get-ScheduledTask {
                $action = @{Execute=$PythonPath; Arguments=(Get-ActionArguments $Component)}
                @{Description=$TaskMarker; Actions=@($action); State='Running'}
            }
            function Get-ScheduledTaskInfo {
                @{LastRunTime=$stamp; LastTaskResult=267009}
            }
            foreach ($stamp in @([datetime]'2026-01-02T03:04:05', $null)) {
                & .\scripts\task-control.ps1 -ConfigPath .\manager.example.json -Operation status -Component mcp
            }
        """)
        proc = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-Command", script], cwd=ROOT, capture_output=True, timeout=22)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([json.loads(line) for line in proc.stdout.splitlines()], [
            {"state": "Running", "last_run": stamp, "last_result": 267009}
            for stamp in ("2026-01-02 03:04:05", None)
        ])

    @unittest.skipUnless(os.name == "nt", "requires Windows PowerShell")
    def test_task_identity_and_ownership(self):
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = dedent(r"""
            $ErrorActionPreference = 'Stop'
            . .\scripts\task-common.ps1 -ConfigPath .\manager.example.json
            function Get-ScheduledTask($TaskPath, $TaskName) {
                if ($TaskPath -ne '\' -or $TaskName -ne $Tasks[$component]) { throw 'Unexpected task' }
                @{Description=$marker; Actions=@(@{Execute=$exe; Arguments=$arguments})}
            }
            foreach ($component in $Tasks.Keys) {
                foreach ($case in 'owned','marker','python','args') {
                    $marker = $TaskMarker
                    $exe = $PythonPath
                    $arguments = Get-ActionArguments $component
                    if ($case -eq 'marker') { $marker = 'Another installation' }
                    if ($case -eq 'python') { $exe = 'other.exe' }
                    if ($case -eq 'args') { $arguments = 'another config' }
                    try {
                        $task = Get-ManagerTask $component
                        if (!$task -or $case -ne 'owned') { throw 'Ownership check failed' }
                    } catch {
                        if ($case -eq 'owned' -or $_.Exception.Message -notlike 'Task name is already owned*') { throw }
                    }
                }
            }
            @{names=$Tasks; marker=$TaskMarker} | ConvertTo-Json -Compress
        """)
        proc = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                               "-Command", script], cwd=ROOT, capture_output=True, timeout=22, check=True)
        identity = json.loads(proc.stdout)
        self.assertEqual(identity["names"], TASK_NAMES)
        self.assertEqual(TASK_NAMES, {"mcp": "VidInspect MCP Manager - MCP",
                                      "tunnel": "VidInspect MCP Manager - Cloudflare"})
        self.assertEqual(identity["marker"], "VidInspect MCP Manager managed task")

    def test_log_events_never_echo_request_material(self):
        line = 'INFO: 127.0.0.1 - "GET /oauth/callback?code=some-private-code HTTP/1.1" 200 OK'
        self.assertEqual(child_event("mcp", line), "HTTP GET 200")
        self.assertEqual(child_event("tunnel", "ERR unauthorized token some-private-token"), "Cloudflare 隧道认证失败")
        self.assertIsNone(child_event("mcp", "secret appears in arbitrary child output"))

    @unittest.skipUnless(os.name == "nt", "requires Windows process jobs")
    def test_candidate_http_process_tree_and_download_diagnostic(self):
        backend = ROOT.parent / "mcp"
        python = sys.executable
        with tempfile.TemporaryDirectory(prefix="test-isolated-", dir=ROOT) as tmp:
            folder = Path(tmp)
            with socket.socket() as sock, socket.socket() as local_sock:
                sock.bind(("127.0.0.1", 0))
                local_sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                local_port = local_sock.getsockname()[1]
            local_url = f"http://127.0.0.1:{local_port}"
            config_file = folder / "manager.json"
            config_file.write_text(json.dumps({"project": str(folder), "python": python,
                                               "port": port, "local_http_port": local_port,
                                               "data_dir": "test-data"}), encoding="utf-8")
            (folder / ".env").write_text(
                "VIDEO_MCP_OAUTH_PASSCODE=fixture-oauth-only\n"
                "VIDEO_MCP_AUTH_TOKEN=fixture-static-only\n"
                "GEMINI_API_KEY_FREE=fixture-key-no-network\n"
                "VIDEO_MCP_CACHE_DIR=fixture-cache\n",
                encoding="utf-8",
            )
            cache = folder / "fixture-cache"
            state = cache / "oauth_state.json"
            report = cache / "fixture123" / "report.json"
            report.parent.mkdir(parents=True)
            state.write_text('{"clients": {}, "grants": {}}', encoding="utf-8")
            state_before = state.read_bytes()
            source = "https://example.test/fixture"
            report.write_text(json.dumps({
                "schema_version": 3, "cache_key": "fixture123", "source": source, "engine_used": "local",
                "segments": [{"start_sec": 0, "end_sec": 3, "visual": "cached segment"}],
                "metadata": {"source": source, "source_type": "url", "duration_sec": 3},
            }), encoding="utf-8")
            config = Config.load(config_file)
            env = os.environ.copy()
            env["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(backend), env.get("PYTHONPATH", "")))
            mcp_fixture = folder / "mcp_fixture.py"
            mcp_fixture.write_text(dedent("""\
                import socket
                import sys
                from functools import partial
                from video_mcp import security, server, service
                from video_mcp.processes import run_media_command

                server.SYNC_WAIT_SECONDS = 0  # Exercise background diagnostics and task correlation.
                service.validate_outbound_redirects = lambda url: url
                security._default_dns_resolver = lambda _host, port: [
                    (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))
                ]

                def runner(argv):
                    assert "--ignore-config" in argv and "--proxy" in argv
                    stderr = ("ERROR: HTTP Error 503: Service Unavailable · 中文下载诊断 "
                              "https://example.com/cdn?sig=fixture-stderr-secret")
                    code = "import sys; sys.stderr.write(sys.argv[1]); sys.exit(37)"
                    return run_media_command([sys.executable, "-B", "-c", code, stderr])

                server.VideoMCPService = partial(service.VideoMCPService, runner=runner)
                raise SystemExit(server.main())
                """), encoding="utf-8")
            manager_fixture = dedent("""\
                import runpy
                import sys
                from pathlib import Path
                from video_manager.config import Config, TASK_NAMES

                server_fixture = sys.argv.pop(1)
                command = Config.command

                def fixture_command(config, component):
                    args = command(config, component)
                    return [*args[:2], server_fixture, *args[4:]]

                Config.command = fixture_command
                runpy.run_path(str(Path.cwd() / "manager.py"), run_name="__main__")
                """)
            argv = [python, "-B", "-c", manager_fixture, str(mcp_fixture),
                    "--config", str(config_file), "--run", "mcp"]
            for attempt in range(2):
                proc = subprocess.Popen(argv, cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    try:
                        wait_for_mcp(config, timeout=8)
                    except RuntimeError:
                        path = config.data_dir / "logs" / "mcp.log"
                        self.fail(path.read_text(encoding="utf-8") if path.exists() else f"worker returned {proc.poll()}")
                    self.assertEqual(http_status(config.local_url + "/.well-known/oauth-authorization-server",
                                                 local=True), 200)
                    self.assertTrue(is_listening(local_port), "local MCP socket is missing")
                    if attempt == 0:
                        duplicate = subprocess.run(argv, cwd=ROOT, env=env, timeout=6, capture_output=True)
                        self.assertEqual(duplicate.returncode, 1)
                        failure_source = "https://example.com/video?token=fixture-source-secret"
                        remote_tools, remote_chunk, failures = self.check_mcp_calls(
                            config.local_url, token="fixture-static-only", failure_source=failure_source,
                        )
                        for error, tool, task_id in failures:
                            self.check_download_log(config.data_dir, failure_source, error, tool, task_id)
                        local_tools, local_chunk, _ = self.check_mcp_calls(local_url)
                        self.assertEqual(local_tools, remote_tools)
                        self.assertEqual(local_chunk, remote_chunk)
                        self.assertEqual(local_chunk["segments"][0]["visual"], "cached segment")
                        self.assertEqual(http_status(local_url + "/.well-known/oauth-authorization-server",
                                                     local=True), 404)
                        for url, headers, expected in (
                            (config.local_url, {"X-Forwarded-For": "127.0.0.1",
                                                "X-Forwarded-Port": str(local_port)}, 401),
                            (local_url, {"Host": "video.example.test"}, 421),
                            (local_url, {"Origin": "https://video.example.test"}, 403),
                        ):
                            with self.assertRaises(HTTPError) as caught:
                                urlopen(Request(url + "/mcp", headers=headers), timeout=4)
                            self.assertEqual(caught.exception.code, expected)
                        self.assertEqual(state.read_bytes(), state_before)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=5)
                until = time.monotonic() + 5
                while (is_listening(port) or is_listening(local_port)) and time.monotonic() < until:
                    time.sleep(0.1)
                self.assertFalse(is_listening(port), "remote MCP survived shutdown of its Manager worker")
                self.assertFalse(is_listening(local_port), "local MCP survived shutdown of its Manager worker")
            combined = (config.data_dir / "logs" / "mcp.log").read_text(encoding="utf-8")
            self.assertNotIn("fixture-static-only", combined)
            self.assertNotIn("fixture-oauth-only", combined)

    def check_download_log(self, data_dir, source, error, tool, task_id):
        self.assertEqual(error["error_code"], "MEDIA_FETCH_FAILED")
        self.assertEqual(error["stage"], "media_download")
        self.assertIs(error["retryable"], False)
        log_path = data_dir / "logs" / "mcp.log"
        prefix = "VIDEO_MEDIA_DIAGNOSTIC "
        event_id = error["diagnostic_id"]
        timing = f"{tool} error {event_id}"
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            log = log_path.read_text(encoding="utf-8")
            if prefix in log and timing in log:
                break
            time.sleep(0.05)
        events = [json.loads(line)["event"] for line in log.splitlines()]
        entry, = [line for line in events if line.startswith(prefix) and event_id in line]
        row = json.loads(entry.removeprefix(prefix))
        self.assertEqual(row["diagnostic_id"], event_id)
        self.assertEqual(row["stage"], "media_download")
        self.assertEqual(row["source_host"], "example.com")
        self.assertEqual(row["source_sha256"], hashlib.sha256(source.encode()).hexdigest())
        self.assertEqual(row["exception_class"], "RuntimeError")
        self.assertEqual(row["ytdlp_exit_code"], 37)
        self.assertEqual(row["reported_http_statuses"], [503])
        self.assertIn("中文下载诊断", row["ytdlp_stderr"])
        event, = [line for line in events if timing in line]
        if task_id:
            self.assertIn(f"task_id={task_id}", event)
        self.assertNotIn("fixture-source-secret", log)
        self.assertNotIn("fixture-stderr-secret", log)
        print(f"Persisted download diagnostic {event_id}: exit 37, HTTP [503], stderr redacted")

    def check_mcp_calls(self, base_url, *, token=None, failure_source=None):
        auth = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        if token:
            auth["Authorization"] = f"Bearer {token}"

        def post(method, params=None, *, request_id=None):
            body = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                body["params"] = params
            if request_id is not None:
                body["id"] = request_id
            request = Request(base_url + "/mcp", headers=auth, data=json.dumps(body).encode())
            with urlopen(request, timeout=5) as response:
                if response.status == 202:
                    return {}
                if session := response.headers.get("Mcp-Session-Id"):
                    auth["Mcp-Session-Id"] = session
                for row in response:
                    decoded = row.decode().strip()
                    if decoded.startswith("data:"):
                        return json.loads(decoded[5:])
                    if decoded.startswith("{"):
                        return json.loads(decoded)
            self.fail("MCP did not return a JSON-RPC response")

        result = post("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "manager-test", "version": "1"}}, request_id=1)
        self.assertIn("result", result)
        auth["MCP-Protocol-Version"] = result["result"]["protocolVersion"]
        post("notifications/initialized")
        tools = post("tools/list", request_id=2)["result"]["tools"]
        self.assertIn("inspect_video", {tool["name"] for tool in tools})
        result = post("tools/call", {"name": "check_environment", "arguments": {}}, request_id=3)["result"]
        self.assertFalse(result.get("isError"), result)
        chunk = post("tools/call", {"name": "read_timeline_chunk", "arguments": {
            "cache_key": "fixture123", "start_time": "0", "end_time": "3",
        }}, request_id=4)["result"]
        self.assertFalse(chunk.get("isError"), chunk)
        failures = []
        if failure_source:
            result = post("tools/call", {"name": "zoom_in_frames", "arguments": {
                "source": failure_source, "start_time": "0", "end_time": "1", "count": 1,
            }}, request_id=5)["result"]
            self.assertTrue(result["isError"])
            failures.append((json.loads(result["content"][0]["text"]), "zoom_in_frames", None))

            result = post("tools/call", {"name": "inspect_video", "arguments": {
                "source": failure_source, "engine": "gemini",
            }}, request_id=6)["result"]
            self.assertFalse(result.get("isError"), result)
            task_id = json.loads(result["content"][0]["text"])["task_id"]
            deadline = time.monotonic() + 5
            while True:
                result = post("tools/call", {"name": "get_video_analysis_progress", "arguments": {
                    "task_id": task_id,
                }}, request_id=7)["result"]
                self.assertFalse(result.get("isError"), result)
                outcome = json.loads(result["content"][0]["text"])
                if outcome["status"] not in ("queued", "running"):
                    break
                self.assertLess(time.monotonic(), deadline, outcome)
                time.sleep(.02)
            self.assertEqual(outcome["status"], "failed")
            failures.append((outcome["error"], "inspect_video", task_id))
        return tools, json.loads(chunk["content"][0]["text"]), failures


if __name__ == "__main__":
    unittest.main()
