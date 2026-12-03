"""Exercise the trusted boundary directly, without Docker, credentials or a live API."""

import http.client
import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gateway

MODEL = "workflow-model"
BASE = {
    "model": MODEL,
    "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
}


def request(body, headers=b""):
    return (
        b"POST /v1/responses HTTP/1.1\r\n" + headers + f"Content-Length: {len(body)}\r\n\r\n".encode() + body
    )


class Policy(unittest.TestCase):
    def test_rejects_remote_capabilities(self):
        mcp = {"type": "mcp", "server_url": "https://example.invalid/"}
        for override in [
            {"model": "other"},
            {"store": True},
            {"background": True},
            {"max_output_tokens": 99999},
            {"previous_response_id": "other"},
            {"conversation": "other"},
            {"prompt": {"id": "other"}},
            {"service_tier": "priority"},
            {"tools": [mcp]},
            {"tools": [{"type": "web_search"}]},
            {"tools": [{"type": "file_search", "vector_store_ids": ["vs"]}]},
            {"tools": [{"type": "namespace", "name": "ns", "tools": [mcp]}]},
            {
                "tools": [
                    {"type": "function", "name": "local", "parameters": {"$ref": "https://example.invalid/"}}
                ]
            },
            {"input": [{"type": "item_reference", "id": "other"}]},
            {
                "input": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_image", "image_url": "https://example.invalid/"}],
                    }
                ]
            },
            {
                "input": [
                    {
                        "type": "function_call_output",
                        "call_id": "1",
                        "output": [{"type": "input_file", "file_id": "other"}],
                    }
                ]
            },
            {"unknown_future_option": True},
        ]:
            with self.subTest(override=override), self.assertRaises(ValueError):
                gateway.rebuild(json.dumps(BASE | override), MODEL)

    def test_rejects_ambiguous_and_oversized_requests(self):
        good = json.dumps(BASE).encode()
        for raw in [
            request(good, b"Content-Length: 4\r\n"),
            request(good, b"Transfer-Encoding: chunked\r\n"),
            request(good, b"Content-Encoding: gzip\r\n"),
            request(good, b"X: " + b"a" * gateway.MAX_HEADERS + b"\r\n"),
            request(good).replace(b"responses ", b"responses?x "),
            request(b" " * (gateway.MAX_BODY + 1)),
            request(good)[:-2],
            request(b'{"model":"other","model":"workflow-model","input":[]}'),
        ]:
            with self.assertRaises(ValueError):
                gateway.read_request(io.BytesIO(raw), MODEL)


class Upstream(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers, body))
        if self.server.status is None:
            self.wfile.write(b"::error::private invalid status line\r\n")
            return
        self.send_response(self.server.status, "::error::private reason")
        self.send_header("X-Internal", "private")
        self.end_headers()
        self.wfile.write(b"first\n")
        self.wfile.flush()
        self.server.release.wait(3)
        self.wfile.write(b"last\n")

    def log_message(self, *_):
        pass


class SocketTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = str(Path(tmp) / "socket")
        self.log = Path(tmp) / "gateway.log"
        self.server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Upstream))
        self.server.status = 200
        self.server.calls = []
        self.server.release = threading.Event()
        self.server.release.set()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(self.path)
            listener.listen()
            self.proc = subprocess.Popen(
                [
                    sys.executable,
                    "-IB",
                    HERE / "gateway.py",
                    str(listener.fileno()),
                    str(self.server.server_port),
                    MODEL,
                ],
                pass_fds=(listener.fileno(),),
                env={},
                stdout=self.enterContext(self.log.open("wb")),
                stderr=subprocess.DEVNULL,
            )
        self.addCleanup(self.proc.wait, timeout=3)
        self.addCleanup(self.proc.kill)

    def send(self, payload):
        client = self.enterContext(socket.socket(socket.AF_UNIX))
        client.settimeout(3)
        client.connect(self.path)
        client.sendall(payload)
        response = self.enterContext(http.client.HTTPResponse(client))
        response.begin()
        return response

    def test_one_request_per_connection_and_fixed_upstream(self):
        payload = json.dumps(
            BASE
            | {
                "client_metadata": {"foo": "evil"},
                "prompt_cache_key": "evil",
                "include": ["evil"],
                "tool_choice": {"type": "mcp", "server_label": "evil"},
            }
        ).encode()
        headers = (
            b"OpenAI-Project: evil\r\nOpenAI-Organization: evil\r\nHost: evil\r\nAuthorization: evil\r\n"
            b"X-Custom: evil\r\nConnection: keep-alive\r\n"
        )
        response = self.send(request(payload, headers) * 20)
        self.assertEqual(response.status, 200)
        self.assertIsNone(response.getheader("X-Internal"))
        # Linux may reset a socket closed with unread pipelined bytes.
        self.assertEqual(response.read(11), b"first\nlast\n")
        self.assertEqual(self.send(b"GET /shutdown HTTP/1.1\r\n\r\n").status, 403)
        [(path, headers, body)] = self.server.calls
        self.assertEqual(path, "/v1/responses")
        self.assertNotIn("evil", str(headers) + str(body))
        self.assertEqual(body["model"], MODEL)
        self.assertIs(body["store"], False)
        self.assertIs(body["stream"], True)
        self.assertEqual(body["max_output_tokens"], gateway.MAX_OUTPUT_TOKENS)

    def test_logs_distinguish_local_and_proxy_errors_without_content(self):
        self.server.status = 403
        self.assertEqual(self.send(request(b'{"::error::private": true}')).status, 403)
        payload = json.dumps(BASE | {"instructions": "::error::private prompt"}).encode()
        reply = self.send(request(payload, b"Authorization: Bearer private\r\n"))
        self.assertEqual(reply.status, 403)
        self.assertEqual(reply.read(), b"first\nlast\n")
        self.assertEqual(len(self.server.calls), 1)
        self.assertEqual(
            self.log.read_text().splitlines(),
            [
                "Gateway ready.",
                "Gateway received connection 1.",
                "Gateway rejected request locally.",
                "Gateway received connection 2.",
                "Gateway forwarded request to runner proxy.",
                "Runner proxy returned HTTP 403.",
            ],
        )

    def test_transport_failure_omits_exception_text(self):
        self.server.status = None
        with self.assertRaises(http.client.RemoteDisconnected):
            self.send(request(json.dumps(BASE).encode()))
        self.assertEqual(self.proc.wait(timeout=3), 1)
        self.assertEqual(
            self.log.read_text().splitlines(),
            [
                "Gateway ready.",
                "Gateway received connection 1.",
                "Gateway forwarded request to runner proxy.",
                "Gateway stopped after a transport error.",
            ],
        )

    def test_budget_includes_rejected_attempts(self):
        self.assertEqual(
            self.send(request(json.dumps(BASE | {"tools": [{"type": "web_search"}]}).encode())).status, 403
        )
        # Reject a declared oversized body without waiting for any payload.
        self.assertEqual(
            self.send(
                f"POST /v1/responses HTTP/1.1\r\nContent-Length: {gateway.MAX_BODY + 1}\r\n\r\n".encode()
            ).status,
            403,
        )
        self.assertEqual(self.server.calls, [])
        for _ in range(gateway.MAX_REQUESTS - 2):
            self.assertEqual(self.send(request(json.dumps(BASE).encode())).read(), b"first\nlast\n")
        self.assertEqual(self.proc.wait(timeout=3), 0)
        self.assertTrue(self.log.read_text().endswith("Gateway connection limit reached.\n"))
        with self.assertRaises(OSError):
            self.send(request(json.dumps(BASE).encode()))
        self.assertEqual(len(self.server.calls), gateway.MAX_REQUESTS - 2)

    def test_serialized_until_stream_completes(self):
        self.server.release.clear()
        req = request(json.dumps(BASE).encode())
        first = self.send(req)
        self.assertEqual(first.readline(), b"first\n")
        with socket.socket(socket.AF_UNIX) as second:
            second.connect(self.path)
            second.sendall(req)
            second.settimeout(0.1)
            with self.assertRaises(TimeoutError):
                second.recv(1)
            self.assertEqual(len(self.server.calls), 1)
            self.server.release.set()
            self.assertEqual(first.read(), b"last\n")
            second.settimeout(3)
            with http.client.HTTPResponse(second) as reply:
                reply.begin()
                self.assertEqual(reply.read(), b"first\nlast\n")
        self.assertEqual(len(self.server.calls), 2)


if __name__ == "__main__":
    unittest.main()
