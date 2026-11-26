"""Exercise MCP over binary pipes against local streaming OpenAI-compatible endpoints."""

from __future__ import annotations

import http.server
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from xml.etree import ElementTree

from inferdiff.recorder import record_stream


ENV_KEY = "fixture-environment-83574"
AMBIENT_KEY = "fixture-ambient-44828"
CI_KEY = "fixture-ci-78231"
DIRECT_KEY = "fixture-direct-48503"
QUERY_SECRET = "|fixture-query-96614"
TRACE_KEY = "fixture-trace-92106"
TRACE_QUERY_SECRET = "|fixture-trace-query-66249"
TRACE_STATUS_SECRET = "fixture-private-status-token-20478"
ROOT = Path(__file__).resolve().parents[1]
OFFLINE_SERVER = """
import os
import runpy
import sys

def block_external_access(event, args):
    if event in {'socket.connect', 'socket.getaddrinfo', 'socket.gethostbyname', 'socket.sendto'}:
        os.write(2, b'Offline MCP request attempted network access\\n')
        raise RuntimeError('Network access in an offline test')
    if event == 'open' and args[0] != os.devnull and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
        os.write(2, b'Offline MCP request attempted a file write\\n')
        raise RuntimeError('File write in an offline test')

sys.addaudithook(block_external_access)
runpy.run_module('inferdiff_mcp.server', run_name='__main__', alter_sys=True)
"""


def _reject_constant(value):
    raise ValueError(value)


def _strict_loads(data):
    return json.loads(data, parse_constant=_reject_constant)


def _sse(*events):
    return "".join(f"data: {json.dumps(event) if isinstance(event, dict) else event}\r\n\r\n" for event in events)


def _tool_delta(index, name, arguments):
    return {
        "index": index,
        "id": f"call-{index}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


@contextmanager
def proxy_endpoint(routes):
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests.append((self.path, dict(self.headers)))
            status, headers, data = routes.get(self.path, (404, {}, {}))
            body = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


def _completion(request, *, truncated, echoed_values):
    """Return deltas, finish reason, and usage for the requested canary."""
    messages = request.get("messages") or []
    prompt = messages[0]["content"] if messages else ""
    finish = "stop"
    prompt_tokens = 30
    completion_tokens = 1
    if "write_config" in prompt:
        # Both servers hit the token limit. Only the honest server reports it.
        finish = "stop" if truncated else "length"
        name = "write_config"
        if truncated and echoed_values:
            name += "/" + "/".join(echoed_values)
        deltas = [{"tool_calls": [_tool_delta(0, name, '{"service_name":"api","desc')]}]
        completion_tokens = 28
    elif "node-a" in prompt:
        finish = "tool_calls"
        deltas = [
            {"tool_calls": [_tool_delta(index, "get_node_status", json.dumps({"node": node}))]}
            for index, node in enumerate(("node-a", "node-b"))
        ]
    elif "原样逐字复述" in prompt:
        deltas = [{"content": prompt.split("：", 1)[1]}]
    elif "01 through 25" in prompt:
        deltas = [{"content": f"{number:02d},"} for number in range(1, 26)]
        completion_tokens = 50
    elif "digits 42" in prompt:
        deltas = [{"content": "42"}]
    elif request.get("ignore_eos") is True:
        deltas = [{"content": "1 2 3 ... 96"}]
        finish = "length"
        completion_tokens = 96
    elif "[nonce:" in prompt:
        deltas = [{"content": "READY"}]
    else:
        deltas = [{"content": "OK"}]
        if request.get("tools"):
            prompt_tokens = 420
    usage = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }
    return deltas, finish, usage


@contextmanager
def openai_endpoint(*, truncated=False, first_delta_delay=None, finish_delay=0):
    model = "model-b" if truncated else "model-a"
    fingerprint = "fp-b" if truncated else "fp-a"
    seen_auth = []
    if first_delta_delay is None:
        first_delta_delay = 0.060 if truncated else 0.030

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            if urlsplit(self.path).path != "/v1/models":
                self.send_error(404)
                return
            seen_auth.append(self.headers.get("Authorization"))
            payload = json.dumps({"data": [{"id": model}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            path = urlsplit(self.path)
            if path.path != "/v1/chat/completions":
                self.send_error(404)
                return
            auth = self.headers.get("Authorization")
            seen_auth.append(auth)
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            # inferdiff's recorder passes through api-version values by default.
            query_values = parse_qs(path.query).get("api-version", [])
            echoed_values = ([auth.split(" ", 1)[1]] if auth and " " in auth else []) + query_values
            deltas, finish, usage = _completion(request, truncated=truncated, echoed_values=echoed_values)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            self.send_event([{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}])
            # inferdiff times the first effective delta from the opening frame.
            # Delay beyond the clock resolution on Windows Python 3.12.
            time.sleep(first_delta_delay)
            for index, delta in enumerate(deltas):
                self.send_event([{"index": 0, "delta": delta, "finish_reason": None}])
                if index == 0 and len(deltas) == 25:  # C7 asks for visibly incremental delivery.
                    time.sleep(0.025)
            if finish_delay:
                time.sleep(finish_delay)
            self.send_event([{"index": 0, "delta": {}, "finish_reason": finish}])
            self.send_event([], usage=usage)
            self.wfile.write(b"data: [DONE]\r\n\r\n")

        def send_event(self, choices, **extra):
            event = {
                "object": "chat.completion.chunk",
                "model": model,
                "system_fingerprint": fingerprint,
                "choices": choices,
                **extra,
            }
            line = "data: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n"
            self.wfile.write(line.encode("utf-8"))
            self.wfile.flush()

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True,
        )
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", seen_auth
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def native_endpoint(protocol):
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = _strict_loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, dict(self.headers), body))
            if protocol == "anthropic":
                events = (
                    {"type": "message_start", "message": {"model": "fixture-model", "usage": {"input_tokens": 3}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                    {"type": "content_block_stop", "index": 0},
                    {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 32}},
                    {"type": "message_stop"},
                )
                payload = "".join(f"event: {event['type']}\r\n{_sse(event)}" for event in events)
            else:
                payload = _sse({
                    "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "MAX_TOKENS"}],
                    "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 32, "totalTokenCount": 34},
                    "modelVersion": f"observed-model-{len(requests)}",
                })
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            self.wfile.write(payload.encode("utf-8"))

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            thread.join()


def record_unredacted_fixture(url, trace_path, *, timing_ms=None, cached_tokens=None, backend_probe=None):
    """Capture a stream, then add fields a third-party trace can retain."""
    record_stream(
        url=url + "/chat/completions",
        request_body={
            "model": "requests-both-endpoints",
            "messages": [{"role": "user", "content": "Call write_config"}],
            "stream": True,
            "max_tokens": 96,
            "ignore_eos": True,
        },
        out_path=trace_path,
        timeout=5,
    )
    records = [_strict_loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    request = records[0]["request"]
    request["url"] += f"?session={TRACE_QUERY_SECRET}"
    request["headers_redacted"]["Authorization"] = f"Bearer {TRACE_KEY}"
    request["headers_redacted"]["X-Fake-Token"] = TRACE_STATUS_SECRET
    assembled = records[-1]["assembled"]
    assembled["tool_calls"][0]["name"] += f"/{TRACE_KEY}/{TRACE_QUERY_SECRET}"
    assembled["terminal_status"] = TRACE_STATUS_SECRET
    if timing_ms is not None:
        records[-1]["timing"].update(ttft_effective_ms=timing_ms, total_ms=timing_ms)
    if cached_tokens is not None:
        assembled["reported_usage"]["cached_tokens"] = cached_tokens
    if backend_probe is not None:
        records[-1]["backend_probe"] = backend_probe
    trace_path.write_text(
        "".join(json.dumps(record, allow_nan=False) + "\n" for record in records),
        encoding="utf-8",
        newline="\n",
    )


class MCPClient:
    def __init__(self, *args, offline=False):
        env = os.environ.copy()
        env.update({
            "MCP_TEST_API_KEY": ENV_KEY,
            "OPENAI_API_KEY": AMBIENT_KEY,
            "ANTHROPIC_API_KEY": AMBIENT_KEY,
            "GEMINI_API_KEY": AMBIENT_KEY,
            "GOOGLE_API_KEY": AMBIENT_KEY,
            "LLM_API_KEY": CI_KEY,
            "NO_PROXY": "127.0.0.1,localhost",
        })
        launcher = ["-c", OFFLINE_SERVER] if offline else ["-m", "inferdiff_mcp.server"]
        self.process = subprocess.Popen(
            [sys.executable, "-B", "-W", "error", *launcher, "--timeout", "5", *args],
            cwd=ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.responses = queue.Queue()
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.next_id = 1
        self.threads = [
            threading.Thread(target=self._read_stdout, daemon=True),
            threading.Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self.threads:
            thread.start()

    def _read_stdout(self):
        with self.process.stdout as pipe:
            for line in pipe:
                self.stdout.extend(line)
                self.responses.put(line)
        self.responses.put(None)

    def _read_stderr(self):
        with self.process.stderr as pipe:
            self.stderr.extend(pipe.read())

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        finally:
            for thread in self.threads:
                thread.join(timeout=5)

    def send_raw(self, data):
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def send(self, payload, *, ending=b"\n"):
        self.send_raw(json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8") + ending)

    def receive(self):
        try:
            line = self.responses.get(timeout=20)
        except queue.Empty:
            raise AssertionError("Timed out waiting for an MCP response") from None
        if line is None:
            raise AssertionError("MCP stdout closed before the expected response")
        if not line.endswith(b"\n") or b"\r" in line:
            raise AssertionError("MCP response was not framed with a single LF")
        return _strict_loads(line.decode("utf-8"))

    def request(self, method, params=None, *, ending=b"\n"):
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        self.next_id += 1
        if params is not None:
            message["params"] = params
        self.send(message, ending=ending)
        response = self.receive()
        if response.get("jsonrpc") != "2.0" or response.get("id") != message["id"]:
            raise AssertionError("Unexpected JSON-RPC version or response ID")
        return response

    def notify(self, method):
        self.send({"jsonrpc": "2.0", "method": method})

    def initialize(self, version):
        result = self.request(
            "initialize",
            {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "stdio-test-客户端", "version": "1"},
            },
            ending=b"\r\n",
        )["result"]
        self.notify("notifications/initialized")
        return result

    def call(self, name, **arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})["result"]


class MCPServerTests(unittest.TestCase):
    def assertCleanExit(self, client):
        self.assertEqual(client.process.returncode, 0)
        self.assertEqual(client.stderr, b"")
        self.assertIsNone(client.responses.get_nowait())

    def tool_data(self, result):
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(result["content"][0]["type"], "text")
        return _strict_loads(result["content"][0]["text"])

    def assertRedacted(self, data, *secrets):
        for secret in secrets:
            self.assertFalse(secret.encode("utf-8") in data, "A fixture credential was disclosed")

    def test_protocol_and_tool_discovery(self):
        for version in ("2024-11-05", "2025-03-26"):
            with self.subTest(version=version):
                with MCPClient() as client:
                    initialized = client.initialize(version)
                    self.assertEqual(initialized["protocolVersion"], version)
                    self.assertEqual(initialized["serverInfo"], {"name": "inferdiff-mcp", "version": "0.3.0"})
                    self.assertIn("tools", initialized["capabilities"])
                    self.assertIn("prompts", initialized["capabilities"])
                    self.assertEqual(initialized["capabilities"]["resources"], {})
                    self.assertEqual(client.request("ping")["result"], {})
                    self.assertEqual(client.request("resources/list")["result"], {"resources": []})
                    tools = client.request("tools/list")["result"]["tools"]
                    self.assertEqual({tool["name"] for tool in tools}, {
                        "doctor_endpoint", "compare_endpoints", "audit_trace_file", "export_issue_report",
                        "rank_endpoints", "replay_trace_bundle", "probe_catalog", "audit_sse_text",
                        "inspect_proxy_status", "generate_ci_config", "render_badge_svg",
                    })
                    for tool in tools:
                        schema = tool["inputSchema"]
                        self.assertEqual(schema["type"], "object")
                        self.assertIsInstance(schema["properties"], dict)
                        self.assertTrue(tool["description"])
                    schemas = {tool["name"]: tool["inputSchema"] for tool in tools}
                    proxy = schemas["inspect_proxy_status"]
                    self.assertEqual(proxy["required"], [])
                    self.assertEqual(proxy["properties"]["proxy_url"]["default"], "http://127.0.0.1:8787")
                    self.assertEqual(proxy["properties"]["breaches_only"]["type"], "boolean")
                    ci = schemas["generate_ci_config"]
                    self.assertEqual(ci["required"], ["target"])
                    self.assertEqual(set(ci["properties"]["target"]["enum"]), {"github-actions", "gitlab-ci", "pre-commit"})
                    self.assertEqual(ci["properties"]["endpoint"]["default"], "https://api.example.com/v1")
                    badge = schemas["render_badge_svg"]
                    self.assertEqual(badge["required"], ["summary"])
                    self.assertEqual(badge["properties"]["summary"]["type"], "object")
                    self.assertEqual(badge["properties"]["label"]["default"], "inferdiff")
                    prompts = client.request("prompts/list")["result"]["prompts"]
                    self.assertIn("verify_streaming_contract", {prompt["name"] for prompt in prompts})
                    result = client.request("prompts/get", {"name": "verify_streaming_contract"})["result"]
                    self.assertTrue(result["messages"])
                    self.assertEqual(
                        client.request("prompts/get", {"name": "unknown-prompt"})["error"]["code"],
                        -32602,
                    )
                self.assertCleanExit(client)

    def test_inspect_proxy_status_filters_findings_and_redacts_wire_data(self):
        private_upstream = "https://relay.internal.example/private"
        provider_key = "sk-" + "proxy-fixture"
        bearer = "proxy-bearer-fixture"
        p0 = {"detector_id": "D1", "severity": "P0", "message": f"Bearer {bearer} at {private_upstream}"}
        encoded_bearer = "encoded-bearer-fixture"
        p1 = {"detector_id": "D4", "severity": "P1", "message": f"Bearer%20{encoded_bearer}"}
        p2 = {"detector_id": "D8", "severity": "P2"}
        events = [
            {"id": "proxy_p0", "p0_breaches": 1, "p1_warnings": 0, "ttft_ms": 83,
             "primary_failure_reason": "Relay failure at private-upstream.example"},
            {"id": "proxy_p1", "findings": [p1, p2]},
            {"id": "proxy_clean", "p0_breaches": 0, "p1_warnings": 0, "findings": [p2]},
        ]
        status = {"requests_total": 3, "recent_events": events, "upstream_url": private_upstream}
        event = {
            **events[0], "findings": [p0, p2], "api_key": provider_key,
            "evidence": {"headers": {"authorization": f"Bearer {DIRECT_KEY}"}, "upstream": private_upstream},
            "path": f"/v1/key/{TRACE_KEY}",
            "frames": [{"seq": 1, "raw_wire": TRACE_STATUS_SECRET}],
        }
        routes = {
            "/_inferdiff/status": (200, {}, status),
            "/_inferdiff/event/proxy_p0": (200, {}, event),
        }
        with proxy_endpoint(routes) as (url, requests), MCPClient("--no-allow-private-urls") as client:
            client.initialize("2025-03-26")
            snapshot = self.tool_data(client.call("inspect_proxy_status", proxy_url=url))
            self.assertEqual(snapshot["status"]["requests_total"], 3)
            self.assertEqual([item["id"] for item in snapshot["status"]["recent_events"]], [
                "proxy_p0", "proxy_p1", "proxy_clean",
            ])
            self.assertNotIn("event", snapshot)
            detail = self.tool_data(client.call(
                "inspect_proxy_status", proxy_url=url.replace("127.0.0.1", "localhost"),
                event_id="proxy_p0", breaches_only=True,
            ))
            recent = detail["status"]["recent_events"]
            self.assertEqual([item["id"] for item in recent], ["proxy_p0", "proxy_p1"])
            self.assertEqual([item["severity"] for item in recent[1]["findings"]], ["P1"])
            self.assertEqual(detail["event"]["id"], "proxy_p0")
            self.assertEqual(detail["event"]["ttft_ms"], 83)
            self.assertIn("D1", {finding["detector_id"] for finding in detail["event"]["findings"]})
        self.assertEqual([path for path, _ in requests], [
            "/_inferdiff/status", "/_inferdiff/status", "/_inferdiff/event/proxy_p0",
        ])
        self.assertTrue(all("authorization" not in {key.lower() for key in headers} for _, headers in requests))
        self.assertRedacted(bytes(client.stdout + client.stderr),
                            private_upstream, "relay.internal.example", provider_key, bearer, DIRECT_KEY,
                            TRACE_KEY, TRACE_STATUS_SECRET, AMBIENT_KEY, encoded_bearer, "private-upstream.example")
        self.assertCleanExit(client)

    def test_inspect_proxy_status_rejects_invalid_urls_and_events_before_network_io(self):
        with MCPClient("--allow-private-urls", offline=True) as client:
            client.initialize("2025-03-26")
            for url in (
                "http://169.254.169.254", "https://evil.example", "http://127.1", "http://127.0.0.2",
                "http://localhost.evil.example", "http://[::ffff:127.0.0.1]", "http://localhost:0",
                f"http://{DIRECT_KEY}@localhost", f"http://localhost?key={DIRECT_KEY}",
            ):
                with self.subTest(url=url):
                    result = client.call("inspect_proxy_status", proxy_url=url)
                    self.assertTrue(result["isError"], result)
                    error = _strict_loads(result["content"][0]["text"])
                    self.assertEqual(error["code"], "invalid_proxy_url")
                    self.assertTrue(error["message"])
            for bad_id in ("..", "../status", "%2e%2e", "id?token=x"):
                result = client.call("inspect_proxy_status", event_id=bad_id)
                self.assertTrue(result["isError"], result)
                self.assertEqual(_strict_loads(result["content"][0]["text"])["code"], "invalid_event_id")
            self.assertTrue(client.call("inspect_proxy_status", breaches_only="true")["isError"])
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY)
        self.assertCleanExit(client)

    def test_inspect_proxy_status_refuses_redirects_and_reports_missing_events(self):
        destination = "https://redirect.internal.example/private"
        cases = (
            ({"/_inferdiff/status": (302, {"Location": destination}, {"msg": DIRECT_KEY})},
             {}, ["/_inferdiff/status"]),
            ({"/_inferdiff/status": (200, {}, {"recent_events": []})}, {"event_id": "missing"},
             ["/_inferdiff/status", "/_inferdiff/event/missing"]),
        )
        for routes, options, paths in cases:
            with proxy_endpoint(routes) as (url, requests), MCPClient() as client:
                client.initialize("2025-03-26")
                result = client.call("inspect_proxy_status", proxy_url=url, **options)
                self.assertTrue(result["isError"], result)
                self.assertEqual(_strict_loads(result["content"][0]["text"])["code"], "proxy_http_error")
            self.assertEqual([path for path, _ in requests], paths)
            self.assertRedacted(bytes(client.stdout + client.stderr), destination, DIRECT_KEY)
            self.assertCleanExit(client)

    def test_generate_ci_config_renders_three_yaml_targets_and_uses_secret_placeholders(self):
        targets = {
            "github-actions": (".github/workflows/inferdiff-canary.yml", (
                r'^"on":\n  workflow_dispatch: \{\}$', r"^jobs:\n  canary:\n    runs-on: .+\n    steps:$",
                r"^          OPENAI_API_KEY: \$\{\{ secrets\.LLM_API_KEY \}\}$",
            )),
            "gitlab-ci": (".gitlab-ci.yml", (
                r"^inferdiff-canary:\n  image: python:.+\n  variables:$", r"^  script:\n    - \|$",
                r'OPENAI_API_KEY="\$LLM_API_KEY"',
            )),
            "pre-commit": (".pre-commit-config.yaml", (
                r"^repos:\n  - repo: local\n    hooks:\n      - id: inferdiff-canary$", r"^        pass_filenames: false$",
                r'os\.environ\.get\("LLM_API_KEY", ""\)',
            )),
        }
        endpoint, model = "https://api.example.net/v1", 'provider/model: "stable" # tag'
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            for target, (path, required) in targets.items():
                with self.subTest(target=target):
                    result = self.tool_data(client.call("generate_ci_config", target=target))
                    self.assertEqual(set(result), {"target", "default_path", "yaml", "notes"})
                    self.assertEqual((result["target"], result["default_path"]), (target, path))
                    self.assertTrue(result["notes"])
                    self.assertIn("https://api.example.com/v1", result["yaml"])
                    for pattern in required:
                        self.assertRegex(result["yaml"], re.compile(pattern, re.M))
                    self.assertTrue(result["yaml"].endswith("\n"))
                    self.assertNotIn("\t", result["yaml"])
                    self.assertNotIn("inferdiff>=0.2", result["yaml"])
            for target in targets:
                result = self.tool_data(client.call(
                    "generate_ci_config", target=target, endpoint=endpoint, model=model, profile="relay",
                ))
                scalars = [json.loads(item) for item in re.findall(r'[:\-] ("(?:[^"\\]|\\.)*")$', result["yaml"], re.M)]
                self.assertIn(endpoint, scalars)
                self.assertIn(f"--model={model}" if target == "pre-commit" else model, scalars)
                self.assertIn("--profile=relay" if target == "pre-commit" else "relay", scalars)
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY, AMBIENT_KEY, ENV_KEY, CI_KEY)
        self.assertCleanExit(client)

    def test_generate_ci_config_rejects_credentials_and_ci_expressions(self):
        sample_key = "sk-" + "ci-private-fixture"
        provider_token = "glpat-" + "ci-private-fixture"
        path_token = "ci-opaque-path-fixture"
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            for target in ("github-actions", "gitlab-ci", "pre-commit"):
                for options in (
                    {"endpoint": f"https://user:{DIRECT_KEY}@api.example.com/v1"},
                    {"endpoint": f"https://api.example.com/v1?api_key={DIRECT_KEY}"},
                    {"endpoint": f"https://api.example.com/v1/{sample_key}"},
                    {"endpoint": f"https://api.example.com/v1/%6bey/{path_token}"},
                    {"endpoint": f"https://api.example.com/v1/sig/{path_token}"},
                    {"model": AMBIENT_KEY},
                    {"model": CI_KEY},
                    {"model": provider_token},
                ):
                    result = client.call("generate_ci_config", target=target, **options)
                    self.assertTrue(result["isError"], result)
            self.assertTrue(client.call("generate_ci_config", target="github-actions", model="${{ github.token }}")["isError"])
            self.assertTrue(client.call("generate_ci_config", target="unsupported")["isError"])
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY, AMBIENT_KEY, CI_KEY,
                            sample_key, provider_token, path_token, "github.token")
        self.assertCleanExit(client)

    def test_render_badge_svg_escapes_text_and_colors_doctor_grades(self):
        label = '<script> & "models"'
        private_upstream = "https://relay.internal.example/private"
        cases = (("A+", "PASS", "#047857"), ("C", "WARN", "#b45309"), ("F", "FAIL", "#be123c"))
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            for grade, status, color in cases:
                with self.subTest(grade=grade):
                    result = self.tool_data(client.call(
                        "render_badge_svg", summary={"grade": grade, "target_url": private_upstream, "api_key": DIRECT_KEY},
                        label=label,
                    ))
                    self.assertEqual(set(result), {"svg", "byte_length", "grade", "status"})
                    self.assertEqual((result["grade"], result["status"]), (grade, status))
                    svg = result["svg"]
                    self.assertEqual(result["byte_length"], len(svg.encode("utf-8")))
                    self.assertLess(result["byte_length"], 3 * 1024)
                    root = ElementTree.fromstring(svg)
                    self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
                    self.assertIn(label, list(root.itertext()))
                    self.assertIn(color, {node.get("fill") for node in root.iter()})
                    self.assertIn("&lt;script&gt;", svg)
                    self.assertNotIn("<script>", svg)
            secret_label = self.tool_data(client.call(
                "render_badge_svg", summary={"grade": "A+", "api_key": DIRECT_KEY},
                label=f"{private_upstream} Bearer {DIRECT_KEY}",
            ))
            self.assertIn("inferdiff", secret_label["svg"])
            long_label = self.tool_data(client.call("render_badge_svg", summary={"grade": "A"}, label="界" * 2500))
            self.assertLess(long_label["byte_length"], 3 * 1024)
            ElementTree.fromstring(long_label["svg"])
            for summary in ({}, {"grade": DIRECT_KEY}, {"grade": []}, "{}"):
                self.assertTrue(client.call("render_badge_svg", summary=summary)["isError"])
        self.assertRedacted(bytes(client.stdout + client.stderr), private_upstream, DIRECT_KEY)
        self.assertCleanExit(client)

    def test_batch_after_version_negotiation(self):
        batch = [
            {"jsonrpc": "2.0", "method": "ping", "id": 301},
            {"jsonrpc": "2.0", "method": "notifications/extra"},
            {"jsonrpc": "2.0", "method": "unknown/method", "id": 302},
        ]
        with MCPClient() as client:
            result = client.initialize("2026-01-01")
            self.assertEqual(result["protocolVersion"], "2025-03-26")
            client.send(batch)
            responses = {response["id"]: response for response in client.receive()}
            self.assertEqual(set(responses), {301, 302})
            self.assertEqual(responses[301]["result"], {})
            self.assertEqual(responses[302]["error"]["code"], -32601)
        self.assertCleanExit(client)

    def test_parse_method_and_argument_errors(self):
        with MCPClient() as client:
            client.initialize("2025-03-26")
            for invalid in (b'{"incomplete":\n', b'\xff\n', b'{"id":NaN}\n', b'{"id":1e999}\n'):
                with self.subTest(invalid=invalid):
                    client.send_raw(invalid)
                    response = client.receive()
                    self.assertEqual(response["error"]["code"], -32700)
                    self.assertIsNone(response["id"])
            self.assertEqual(client.request("unknown/method")["error"]["code"], -32601)
            self.assertEqual(client.request(f"Bearer {DIRECT_KEY}")["error"]["code"], -32601)
            client.send({
                "jsonrpc": "2.0",
                "id": f"test-request-{DIRECT_KEY}",
                "method": "tools/call",
                "params": {"name": "doctor_endpoint", "arguments": {"api_key": DIRECT_KEY}},
            })
            private_id_response = client.receive()
            self.assertIsNone(private_id_response["id"])
            self.assertEqual(private_id_response["error"]["code"], -32600)
            client.send({"jsonrpc": "2.0", "id": 400, "method": False})
            self.assertEqual(client.receive()["error"]["code"], -32600)
            self.assertTrue(client.call("unknown_tool")["isError"])
            for name, args in (
                ("doctor_endpoint", {}),
                ("doctor_endpoint", {"url": 12}),
                ("doctor_endpoint", {"url": "http://127.0.0.1", "profile": "bad"}),
                ("compare_endpoints", {"url_a": "http://127.0.0.1"}),
                ("audit_trace_file", {"trace_path": 3}),
                ("export_issue_report", {"trace_path": "trace.jsonl", "extra": True}),
            ):
                with self.subTest(name=name, args=args):
                    self.assertTrue(client.call(name, **args)["isError"])
            self.assertEqual(
                client.request("tools/call", {"name": "doctor_endpoint", "arguments": []})["error"]["code"],
                -32602,
            )
            self.assertEqual(client.request("ping")["result"], {})
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY)
        self.assertCleanExit(client)

    def test_tool_calls_and_credential_redaction(self):
        with (
            openai_endpoint() as (url_a, auth_a),
            openai_endpoint(truncated=True) as (url_b, auth_b),
            tempfile.TemporaryDirectory() as directory,
            MCPClient() as client,
        ):
            trace_path = Path(directory) / "端点.trace.jsonl"
            report_path = Path(directory) / "doctor.html"
            record_unredacted_fixture(url_b, trace_path)

            client.initialize("2025-03-26")
            self.assertEqual(client.request("ping")["result"], {})

            good = self.tool_data(client.call(
                "doctor_endpoint", url=url_a, profile="quick", api_key_env="MCP_TEST_API_KEY",
            ))
            self.assertNotEqual(good["grade"], "F")
            self.assertEqual(good["p0_breaches"], [])
            self.assertGreater(good["latency_ms"], 0)
            self.assertGreater(good["ttft_ms"], 0)
            self.assertIn("PASS", {row["status"] for row in good["checks"]})

            first_unauthenticated_request = len(auth_a)
            self.tool_data(client.call("doctor_endpoint", url=url_a, profile="relay"))
            unauthenticated_requests = auth_a[first_unauthenticated_request:]
            self.assertTrue(unauthenticated_requests)
            self.assertTrue(all(not header for header in unauthenticated_requests))

            bad = self.tool_data(client.call(
                "doctor_endpoint", url=f"{url_b}?api-version={QUERY_SECRET}",
                model="comparison-model", profile="quick", api_key=DIRECT_KEY,
                report_path=str(report_path),
            ))
            self.assertEqual(bad["grade"], "F")
            self.assertGreater(bad["p0_count"], 0)
            self.assertTrue(bad["p0_breaches"])
            self.assertEqual(Path(bad["report_path"]), report_path)
            html = report_path.read_bytes()
            self.assertIn(b"<html", html)
            self.assertRedacted(html, DIRECT_KEY, QUERY_SECRET[1:])

            private_path = report_path.with_name(f"{DIRECT_KEY}.html")
            requests_before = len(auth_b)
            rejected = client.call("doctor_endpoint", url=url_b, api_key=DIRECT_KEY, report_path=str(private_path))
            self.assertTrue(rejected["isError"])
            self.assertFalse(private_path.exists())
            self.assertEqual(len(auth_b), requests_before)

            compared = client.call(
                "compare_endpoints", url_a=url_a, url_b=url_b,
                model="comparison-model", api_key_env="MCP_TEST_API_KEY",
            )
            compare_data = self.tool_data(compared)
            for field in ("model_swap", "fingerprint_swap", "finish_reason_divergence", "contract_breach"):
                self.assertTrue(compare_data[field], field)
            self.assertGreater(compare_data["ttft_ratio"], 0)
            self.assertNotEqual(compare_data["a"]["grade"], "F")
            self.assertEqual(compare_data["b"]["grade"], "F")
            markdown = compared["content"][1]["text"]
            self.assertIn("|", markdown)
            self.assertIn("TTFT", markdown)

            audited = self.tool_data(client.call("audit_trace_file", trace_path=str(trace_path)))
            self.assertIn("D1", {finding["detector_id"] for finding in audited["p0_findings"]})
            self.assertIn("D3", {finding["detector_id"] for finding in audited["p1_findings"]})
            self.assertEqual(audited["frame_statistics"]["total_frames"], 5)
            self.assertEqual(audited["frame_statistics"]["done_frames"], 1)

            exported = self.tool_data(client.call("export_issue_report", trace_path=str(trace_path)))
            report_lines = exported["markdown"].splitlines()
            self.assertGreater(len(report_lines), 2)
            self.assertLessEqual(len(report_lines), 25)
            self.assertEqual(exported["line_count"], len(report_lines))
            self.assertIn("curl", exported["markdown"])

            self.assertIn(f"Bearer {ENV_KEY}", auth_a)
            self.assertIn(f"Bearer {ENV_KEY}", auth_b)
            self.assertIn(f"Bearer {DIRECT_KEY}", auth_b)
            self.assertNotIn(f"Bearer {DIRECT_KEY}", auth_a)

        self.assertRedacted(
            bytes(client.stdout + client.stderr),
            ENV_KEY, AMBIENT_KEY, DIRECT_KEY, QUERY_SECRET[1:], TRACE_KEY, TRACE_QUERY_SECRET[1:],
            TRACE_STATUS_SECRET[:16],
        )
        self.assertCleanExit(client)

    def test_private_urls_can_be_disabled(self):
        with (
            openai_endpoint() as (url, seen_auth),
            MCPClient("--no-allow-private-urls") as client,
        ):
            client.initialize("2025-03-26")
            result = client.call("doctor_endpoint", url=url, model="test", api_key=DIRECT_KEY)
            self.assertTrue(result["isError"])
            result = client.call("rank_endpoints", endpoints=[
                {"label": "first", "base_url": url, "model": "test", "api_key": DIRECT_KEY},
                {"label": "second", "base_url": url, "model": "test"},
            ])
            self.assertTrue(result["isError"])
            self.assertEqual(seen_auth, [])
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY)
        self.assertCleanExit(client)

    def test_audit_sse_text_responses_completed_with_truncated_tool_json(self):
        stream = _sse(
            {"type": "response.output_item.added", "output_index": 0,
             "item": {"id": "fc_1", "type": "function_call", "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": "fc_1",
             "delta": '{"city":'},
            {"type": "response.completed", "response": {"status": "completed"}},
        )
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            result = self.tool_data(client.call("audit_sse_text", text=stream))
        self.assertCleanExit(client)
        self.assertEqual((result["grade"], result["protocol"], result["frame_count"]), ("F", "openai-responses", 3))
        self.assertIn(("C1", "P0"), {(finding["id"], finding["severity"]) for finding in result["findings"]})
        self.assertIn("C1", result["issue_markdown"])
        self.assertLessEqual(len(result["issue_markdown"].splitlines()), 25)

    def test_audit_sse_text_anthropic_end_turn_with_truncated_tool_json(self):
        stream = _sse(
            {"type": "message_start", "message": {"usage": {"input_tokens": 4, "output_tokens": 0}}},
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "tool_use", "id": "toolu_1", "name": "lookup", "input": {}}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "input_json_delta", "partial_json": '{"city":'}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        )
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            result = self.tool_data(client.call("audit_sse_text", text=stream))
        self.assertCleanExit(client)
        self.assertEqual((result["grade"], result["protocol"], result["frame_count"]), ("F", "anthropic", 6))
        self.assertIn(("C9", "P0"), {(finding["id"], finding["severity"]) for finding in result["findings"]})

    def test_audit_sse_text_gemini_utf8_replacement(self):
        stream = _sse({
            "candidates": [{"content": {"parts": [{"text": "city \ufffd"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 2, "totalTokenCount": 4},
        })
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            result = self.tool_data(client.call("audit_sse_text", text=stream))
        self.assertCleanExit(client)
        self.assertEqual((result["grade"], result["protocol"], result["frame_count"]), ("F", "gemini", 1))
        self.assertIn(("C10", "P0"), {(finding["id"], finding["severity"]) for finding in result["findings"]})
        self.assertIn("U+FFFD", result["issue_markdown"])

    def test_audit_sse_text_jsonl_tool_index_collision_and_missing_usage(self):
        events = (
            {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                _tool_delta(0, "first", "{}"), {**_tool_delta(0, "second", "{}"), "id": "call-second"},
            ]}}]},
            {"choices": [{"index": 0, "finish_reason": "tool_calls", "delta": {}}]},
            "[DONE]",
        )
        records = [{"type": "header", "dialect": "openai-chat", "request": {
            "body": {"stream_options": {"include_usage": True}},
        }}]
        records.extend({"type": "frame", "raw_wire": _sse(event), "seq": seq} for seq, event in enumerate(events))
        records.append({"type": "summary", "total_frames": len(events)})
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            result = self.tool_data(client.call("audit_sse_text", text="\n".join(map(json.dumps, records))))
        self.assertCleanExit(client)
        self.assertEqual((result["protocol"], result["frame_count"]), ("openai-chat", 3))
        self.assertTrue({"C4", "C5"} <= {finding["id"] for finding in result["findings"]})

    def test_audit_sse_text_honest_cutoff_and_dialect_validation(self):
        stream = _sse(
            {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [
                _tool_delta(0, "lookup", '{"city":'),
            ]}}]},
            {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"Bei'}}]}}]},
            {"choices": [{"index": 0, "finish_reason": "length", "delta": {}}]},
            "[DONE]",
        )
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            result = self.tool_data(client.call("audit_sse_text", text=stream, dialect="openai-chat"))
            complete = _sse(
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}}]},
                {"choices": [{"index": 0, "finish_reason": "stop", "delta": {}}]},
                {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 1}},
                "[DONE]",
            )
            usage_request = 'event: request\r\ndata: {"stream_options":{"include_usage":true}}\r\n\r\n'
            completed = self.tool_data(client.call("audit_sse_text", text=usage_request + complete))
            self.assertEqual((completed["grade"], completed["findings"]), ("A", []))
            self.assertTrue(client.call("audit_sse_text", text=stream, dialect="unsupported")["isError"])
        self.assertCleanExit(client)
        self.assertEqual((result["grade"], result["protocol"], result["frame_count"]), ("A", "openai-chat", 4))
        self.assertEqual(result["findings"], [])

    def test_audit_sse_text_redacts_all_credential_forms(self):
        secrets = (
            "sk-" + "shortfixture", "redact-header-fixture", "redact-bearer-fixture", "redact-query-fixture",
            "redact+relative-fixture",
        )
        stream = _sse(
            {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [_tool_delta(
                0, secrets[0], '{"x-api-key":"' + secrets[1] + '","Authorization":"Bearer ' + secrets[2] +
                '","url":"https://example.invalid/inference?key=' + secrets[3] + '","link":"?key=' + quote(secrets[4]),
            )]}}]},
            {"choices": [{"index": 0, "finish_reason": "stop", "delta": {}}]},
            "[DONE]",
        )
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            raw_result = client.call("audit_sse_text", text=stream)
            result = self.tool_data(raw_result)
            self.assertTrue(result["findings"])
            self.assertRedacted(json.dumps(raw_result).encode("utf-8"), *secrets)
            client.send({
                "jsonrpc": "2.0", "id": secrets[4], "method": "tools/call",
                "params": {"name": "audit_sse_text", "arguments": {"text": stream}},
            })
            self.assertIsNone(client.receive()["id"])
        self.assertRedacted(bytes(client.stdout + client.stderr), *secrets)
        self.assertCleanExit(client)

    def test_live_native_protocols_dispatch_or_return_structured_error(self):
        supports_protocol = find_spec("inferdiff.gemini") is not None
        for protocol, dialect, probe, header, path in (
            ("anthropic", "anthropic-messages", "C9", "x-api-key", "/v1/messages"),
            ("gemini", "gemini-sse", "C10", "x-goog-api-key", "/v1beta/models/fixture-model:streamGenerateContent?alt=sse"),
        ):
            with self.subTest(protocol=protocol), native_endpoint(protocol) as (url, requests), MCPClient(
                offline=not supports_protocol,
            ) as client:
                client.initialize("2025-03-26")
                args = {"protocol": protocol, "model": "fixture-model"}
                doctor = client.call("doctor_endpoint", url=url, api_key=DIRECT_KEY, **args)
                compare = client.call("compare_endpoints", url_a=url, url_b=url, api_key_env_a="MCP_TEST_API_KEY", **args)
                if supports_protocol:
                    data = self.tool_data(doctor)
                    self.assertEqual(data["dialect"], dialect)
                    self.assertIn((probe, "PASS"), {(row["probe_id"], row["status"]) for row in data["checks"]})
                    compared = self.tool_data(compare)
                    self.assertFalse(compared["contract_breach"])
                    if protocol == "gemini":
                        self.assertEqual(compared["a"]["observed_models"], ["observed-model-2"])
                        self.assertEqual(compared["b"]["observed_models"], ["observed-model-3"])
                        self.assertTrue(compared["model_swap"])
                        self.assertEqual(compared["verdict"], "SUSPECTED_MODEL_MISMATCH")
                    self.assertEqual([request[0] for request in requests], [path] * 3)
                    headers = [{key.lower(): value for key, value in request[1].items()} for request in requests]
                    self.assertEqual([item.get(header) for item in headers], [DIRECT_KEY, ENV_KEY, ""])
                    self.assertTrue(all("authorization" not in item for item in headers))
                else:
                    for result in (doctor, compare):
                        self.assertTrue(result["isError"])
                        error = _strict_loads(result["content"][0]["text"])
                        self.assertEqual((error["code"], error["protocol"]), ("unsupported_protocol", protocol))
                        self.assertIn("inferdiff", error["message"])
                    self.assertEqual(requests, [])
            self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY, ENV_KEY, AMBIENT_KEY)
            self.assertCleanExit(client)

    def test_rank_endpoints_prefers_honesty_then_ttft(self):
        with (
            openai_endpoint(truncated=True, first_delta_delay=0.030) as (liar_url, liar_auth),
            openai_endpoint(first_delta_delay=0.100, finish_delay=0.170) as (fast_url, fast_auth),
            openai_endpoint(first_delta_delay=0.200) as (slow_url, slow_auth),
            MCPClient("--allow-private-urls") as client,
        ):
            client.initialize("2025-03-26")
            result = client.call("rank_endpoints", endpoints=[
                {
                    "label": f"fast-lying {DIRECT_KEY}",
                    "base_url": f"{liar_url}?api-version={quote(QUERY_SECRET)}",
                    "model": "model-b",
                    "api_key": DIRECT_KEY,
                },
                {"label": "slow-honest", "base_url": slow_url, "model": "model-a"},
                {
                    "label": "fast-honest",
                    "base_url": fast_url,
                    "model": "model-a",
                    "api_key_env": "MCP_TEST_API_KEY",
                },
            ])
            data = self.tool_data(result)
            fast, slow, liar = data["rankings"]
            self.assertEqual([fast["rank"], slow["rank"], liar["rank"]], [1, 2, 3])
            self.assertEqual([fast["label"], slow["label"]], ["fast-honest", "slow-honest"])
            self.assertTrue(liar["label"].startswith("fast-lying"))
            self.assertEqual(fast["grade"], slow["grade"])
            self.assertEqual([fast["p0_count"], slow["p0_count"]], [0, 0])
            self.assertEqual(liar["grade"], "F")
            self.assertGreater(liar["p0_count"], 0)
            self.assertLess(0, liar["ttft_ms"])
            self.assertLess(liar["ttft_ms"], fast["ttft_ms"])
            self.assertLess(fast["ttft_ms"], slow["ttft_ms"])
            self.assertLess(liar["latency_ms"], fast["latency_ms"])
            self.assertGreater(fast["latency_ms"], slow["latency_ms"])

            markdown = result["content"][1]["text"]
            self.assertEqual(data["markdown"], markdown)
            self.assertIn("TTFT", markdown)
            self.assertIn("P0", markdown)
            self.assertLess(markdown.index("fast-honest"), markdown.index("slow-honest"))
            self.assertLess(markdown.index("slow-honest"), markdown.index("fast-lying"))
            self.assertTrue(liar_auth and all(header == f"Bearer {DIRECT_KEY}" for header in liar_auth))
            self.assertTrue(fast_auth and all(header == f"Bearer {ENV_KEY}" for header in fast_auth))
            self.assertTrue(slow_auth and all(not header for header in slow_auth))
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY, ENV_KEY, AMBIENT_KEY, QUERY_SECRET[1:])
        self.assertCleanExit(client)

    def test_rank_endpoints_validates_the_entire_list_before_probing(self):
        endpoint = {"label": "valid", "base_url": "http://127.0.0.1:1/v1", "model": "test"}
        with MCPClient(offline=True) as client:
            client.initialize("2025-03-26")
            for endpoints in (
                [endpoint], [endpoint] * 6, [endpoint, {"base_url": endpoint["base_url"]}],
                [endpoint, {**endpoint, "api_key": DIRECT_KEY, "api_key_env": "MCP_TEST_API_KEY"}],
                [endpoint, {**endpoint, "base_url": f"http://user:{DIRECT_KEY}@127.0.0.1/v1"}],
            ):
                self.assertTrue(client.call("rank_endpoints", endpoints=endpoints)["isError"])
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY, ENV_KEY, AMBIENT_KEY)
        self.assertCleanExit(client)

    def test_replay_trace_bundle_diffs_directories_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            baseline, candidate = root / "baseline", root / "candidate"
            for bundle in (baseline, candidate):
                (bundle / "nested").mkdir(parents=True)
            new_trace = "nested/new.trace.jsonl"
            fixed_trace = "fixed.trace.jsonl"
            unchanged_trace = "unchanged.trace.jsonl"
            backend_probe = {
                "lmcache_mp": {"delta_l2_load_completed": 1},
                "proc_io": {"prefill_window": {"delta_write_bytes_net": 64 * 1024**2}},
            }
            with openai_endpoint() as (url, _):
                record_unredacted_fixture(
                    url, baseline / new_trace, timing_ms=100, cached_tokens=0, backend_probe=backend_probe,
                )
            with openai_endpoint(truncated=True) as (url, _):
                record_unredacted_fixture(url, candidate / new_trace, timing_ms=10, cached_tokens=12)
            honest = (baseline / new_trace).read_bytes()
            breach = (candidate / new_trace).read_bytes()
            (baseline / fixed_trace).write_bytes(breach)
            (candidate / fixed_trace).write_bytes(honest)
            for bundle in (baseline, candidate):
                (bundle / unchanged_trace).write_bytes(breach)

            with MCPClient(offline=True) as client:
                client.initialize("2025-03-26")
                arguments = {"path": str(candidate), "baseline_dir": str(baseline)}
                diff = self.tool_data(client.call("replay_trace_bundle", **arguments))
                self.assertEqual(diff, self.tool_data(client.call("replay_trace_bundle", **arguments)))
                for section, trace in (
                    ("NEW_BREACHES", new_trace), ("FIXED_BREACHES", fixed_trace), ("UNCHANGED", unchanged_trace),
                ):
                    matches = [item for item in diff[section] if item["detector_id"] == "D1"]
                    self.assertEqual([(item["trace"], item["severity"]) for item in matches], [(trace, "P0")])
                new_findings = {(item["trace"], item["detector_id"]) for item in diff["NEW_BREACHES"]}
                self.assertIn((new_trace, "D5"), new_findings)
                # The v0.2 replay API also checks TTFT drift against backend I/O counters.
                self.assertEqual((fixed_trace, "D8") in new_findings, find_spec("inferdiff.replay") is not None)

                single = self.tool_data(client.call("replay_trace_bundle", path=str(candidate / new_trace)))
                self.assertIn("D1", {item["detector_id"] for item in single["NEW_BREACHES"]})
                self.assertEqual(single["FIXED_BREACHES"], [])
                self.assertEqual(single["UNCHANGED"], [])
                malformed = root / f"{DIRECT_KEY}.trace.jsonl"
                malformed.write_text(f"{{broken: {TRACE_KEY}", encoding="utf-8")
                self.assertTrue(client.call("replay_trace_bundle", path=str(malformed))["isError"])
                self.assertTrue(client.call(
                    "replay_trace_bundle", path=str(candidate), baseline_dir=str(malformed),
                )["isError"])
        self.assertRedacted(
            bytes(client.stdout + client.stderr), DIRECT_KEY, TRACE_KEY, TRACE_QUERY_SECRET[1:], TRACE_STATUS_SECRET,
        )
        self.assertCleanExit(client)

    def test_probe_catalog_is_complete_and_offline(self):
        with MCPClient(offline=True) as client:
            client.initialize("2024-11-05")
            catalog = self.tool_data(client.call("probe_catalog"))["probes"]
            ids = {f"C{index}" for index in range(1, 11)} | {f"D{index}" for index in range(1, 9)}
            self.assertEqual({probe["id"] for probe in catalog}, ids)
            self.assertEqual(len(catalog), len(ids))
            for probe in catalog:
                with self.subTest(probe=probe["id"]):
                    self.assertTrue(probe["description"].strip())
                    self.assertIn(probe["severity"], ("P0", "P1", "P2"))
                    if probe["id"] in ("D5", "D6", "D7", "D8"):
                        self.assertEqual(probe["recommended_profile"], "replay")
                    else:
                        self.assertIn(probe["recommended_profile"], ("quick", "full", "relay"))
            self.assertTrue(client.call("probe_catalog", api_key=DIRECT_KEY)["isError"])
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY)
        self.assertCleanExit(client)

    def test_trace_resources_are_compact_redacted_and_confined(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            traces = root / "traces"
            (traces / "nested").mkdir(parents=True)
            (traces / "dir.trace.jsonl").mkdir()
            (traces / "other.jsonl").write_text("{}", encoding="utf-8")
            relpath = "nested/样本 #1.trace.jsonl"
            uri = "inferdiff://traces/" + quote(relpath)
            outside = root / "secret.trace.jsonl"
            with openai_endpoint(truncated=True) as (url, _):
                record_unredacted_fixture(url, traces / relpath)
            trace = (traces / relpath).read_bytes()
            outside.write_bytes(trace)
            (traces / "z.trace.jsonl").write_text(f"{{broken: {DIRECT_KEY}", encoding="utf-8")
            credential_name = f"{AMBIENT_KEY}.trace.jsonl"
            (traces / credential_name).write_bytes(trace)
            blocked_paths = [
                "../secret.trace.jsonl", "%2E%2E/secret.trace.jsonl", "%2E%2E%5Csecret.trace.jsonl", credential_name,
            ]
            for name, target in (("link.trace.jsonl", outside), ("linked", root)):
                try:
                    (traces / name).symlink_to(target, target_is_directory=target.is_dir())
                except (NotImplementedError, OSError):
                    continue  # Windows may require permission to create symlinks.
                blocked_paths.append(name if target.is_file() else f"{name}/secret.trace.jsonl")

            with MCPClient("--trace-dir", str(traces), offline=True) as client:
                client.initialize("2025-03-26")
                resources = client.request("resources/list")["result"]["resources"]
                self.assertEqual([item["uri"] for item in resources], [uri, "inferdiff://traces/z.trace.jsonl"])
                self.assertEqual(resources[0]["mimeType"], "application/json")
                (resource,) = client.request("resources/read", {"uri": uri})["result"]["contents"]
                self.assertEqual(resource["uri"], uri)
                self.assertEqual(resource["mimeType"], "application/json")
                summary = _strict_loads(resource["text"])
                self.assertEqual(summary["frame_statistics"]["total_frames"], 5)
                self.assertEqual(summary["frame_statistics"]["done_frames"], 1)
                self.assertIn("D1", {finding["detector_id"] for finding in summary["findings"]})
                for field in ("raw_wire", "request", "assembled", "headers_redacted", "tool_calls"):
                    self.assertNotIn(f'"{field}"', resource["text"])
                for path in blocked_paths:
                    with self.subTest(path=path):
                        response = client.request("resources/read", {"uri": f"inferdiff://traces/{path}"})
                        self.assertIn("error", response)
                for path in ("../secret", f"../{DIRECT_KEY}.trace.jsonl", f"{quote(relpath)}?token={DIRECT_KEY}"):
                    response = client.request("resources/read", {"uri": f"inferdiff://traces/{path}"})
                    self.assertEqual(response["error"]["code"], -32602)
                missing = client.request("resources/read", {"uri": "inferdiff://traces/missing.trace.jsonl"})
                self.assertEqual(missing["error"]["code"], -32002)
                malformed = client.request("resources/read", {"uri": "inferdiff://traces/z.trace.jsonl"})
                self.assertIn("error", malformed)
                self.assertEqual(client.request("ping")["result"], {})
        self.assertRedacted(
            bytes(client.stdout + client.stderr), AMBIENT_KEY, DIRECT_KEY, TRACE_KEY, TRACE_QUERY_SECRET[1:],
            TRACE_STATUS_SECRET,
        )
        self.assertCleanExit(client)


if __name__ == "__main__":
    unittest.main()
