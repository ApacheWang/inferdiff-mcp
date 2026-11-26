"""Exercise MCP over binary pipes against local streaming OpenAI-compatible endpoints."""

from __future__ import annotations

import http.server
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from inferdiff.recorder import record_stream


ENV_KEY = "fixture-environment-83574"
AMBIENT_KEY = "fixture-ambient-44828"
DIRECT_KEY = "fixture-direct-48503"
QUERY_SECRET = "|fixture-query-96614"
TRACE_KEY = "fixture-trace-92106"
TRACE_QUERY_SECRET = "|fixture-trace-query-66249"
TRACE_STATUS_SECRET = "fixture-private-status-token-20478"
ROOT = Path(__file__).resolve().parents[1]


def _reject_constant(value):
    raise ValueError(value)


def _strict_loads(data):
    return json.loads(data, parse_constant=_reject_constant)


def _tool_delta(index, name, arguments):
    return {
        "index": index,
        "id": f"call-{index}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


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
def openai_endpoint(*, truncated=False):
    model = "model-b" if truncated else "model-a"
    fingerprint = "fp-b" if truncated else "fp-a"
    seen_auth = []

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
            # Both delays exceed the clock resolution on Windows Python 3.12.
            time.sleep(0.060 if truncated else 0.030)
            for delta in deltas:
                self.send_event([{"index": 0, "delta": delta, "finish_reason": None}])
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


def record_unredacted_fixture(url, trace_path):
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
    trace_path.write_text(
        "".join(json.dumps(record, allow_nan=False) + "\n" for record in records),
        encoding="utf-8",
        newline="\n",
    )


class MCPClient:
    def __init__(self, *args):
        env = os.environ.copy()
        env.update({
            "MCP_TEST_API_KEY": ENV_KEY,
            "OPENAI_API_KEY": AMBIENT_KEY,
            "NO_PROXY": "127.0.0.1,localhost",
        })
        self.process = subprocess.Popen(
            [sys.executable, "-W", "error", "-m", "inferdiff_mcp.server", "--timeout", "5", *args],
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
                    self.assertEqual(initialized["serverInfo"]["name"], "inferdiff-mcp")
                    self.assertIn("tools", initialized["capabilities"])
                    self.assertIn("prompts", initialized["capabilities"])
                    self.assertEqual(client.request("ping")["result"], {})
                    tools = client.request("tools/list")["result"]["tools"]
                    self.assertEqual({tool["name"] for tool in tools}, {
                        "doctor_endpoint", "compare_endpoints", "audit_trace_file", "export_issue_report",
                    })
                    for tool in tools:
                        schema = tool["inputSchema"]
                        self.assertEqual(schema["type"], "object")
                        self.assertTrue(schema["properties"])
                        self.assertTrue(tool["description"])
                    prompts = client.request("prompts/list")["result"]["prompts"]
                    self.assertIn("verify_streaming_contract", {prompt["name"] for prompt in prompts})
                    result = client.request("prompts/get", {"name": "verify_streaming_contract"})["result"]
                    self.assertTrue(result["messages"])
                    self.assertEqual(
                        client.request("prompts/get", {"name": "unknown-prompt"})["error"]["code"],
                        -32602,
                    )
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
            self.assertEqual(len(client.request("tools/list")["result"]["tools"]), 4)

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
            self.assertEqual(seen_auth, [])
        self.assertRedacted(bytes(client.stdout + client.stderr), DIRECT_KEY)
        self.assertCleanExit(client)


if __name__ == "__main__":
    unittest.main()
