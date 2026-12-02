"""Run with python3 -IB docker/test_worker.py. Set TEST_DOCKER=1 on Linux for integration."""

import base64
import json
import os
import platform
import resource
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch as replace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner

SECRET = "synthetic-host-only-credential"


def fixture(root, profile):
    repo = root / "live"
    repo.mkdir()
    (repo / "action.yml").write_text("original\n")
    (repo / "link").symlink_to(root / "host-secret")
    (root / "host-secret").write_text(SECRET)
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "fixture"]):
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=repo,
            env=dict(runner.CLEAN, GIT_CONFIG_GLOBAL="/dev/null"),
            check=True,
        )
    (repo / "untracked").write_text(SECRET)
    (repo / ".git" / "credential").write_text(SECRET)
    env = {
        "GITHUB_WORKSPACE": str(repo),
        "PROFILE": profile,
        "PROMPT_FILE": "action.yml",
        "GITHUB_OUTPUT": str(root / "output"),
        "RUNNER_TEMP": str(root),
        "MODEL": "gpt-5.4",
        "GITHUB_TOKEN": SECRET,
        "ACTIONS_RUNTIME_TOKEN": SECRET,
        "PROXY_KEY": SECRET,
        "GITHUB_OIDC": "false",
    }
    runner.stage(root, env)
    return env


class Responses(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/responses" or self.headers["Authorization"] != "Bearer " + SECRET:
            self.send_error(403)
            return
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if (
            request["model"] != "gpt-5.4"
            or request["store"] is not False
            or request.get("max_output_tokens") != 4096
            or "client_metadata" in request
        ):
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        outputs = [item for item in request["input"] if item.get("type") == "function_call_output"]
        if outputs:
            success = "READ_OK" in str(outputs[-1]["output"]) and any(
                item.get("type") == "reasoning" and item.get("encrypted_content") == "opaque"
                for item in request["input"]
            )
            message = {
                "type": "message",
                "id": "m1",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "STREAM_OK" if success else "FAILED"}],
            }
        else:
            cmd = "grep -qx original action.yml && echo READ_OK; if test -w action.yml; then echo edited > action.yml; fi"
            message = {
                "type": "function_call",
                "call_id": "c1",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": cmd}),
            }
        events = [{"type": "response.created", "response": {"id": "r1"}}]
        if not outputs:
            events.append(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "reasoning",
                        "id": "rs_1",
                        "summary": [],
                        "encrypted_content": "opaque",
                    },
                }
            )
        for event in events + [
            {"type": "response.output_item.done", "item": message},
            {"type": "response.completed", "response": {"id": "r1"}},
        ]:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()

    def log_message(self, *_):
        pass


@contextmanager
def mock_proxy(root):
    with HTTPServer(("127.0.0.1", 0), Responses) as upstream:
        threading.Thread(target=upstream.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{upstream.server_port}/v1/responses"
            with runner.proxy(root, SECRET, ["--upstream-url", url], model="gpt-5.4"):
                pid = json.loads((root / "info.json").read_bytes())["pid"]
                assert resource.prlimit(pid, resource.RLIMIT_AS) == (1 << 30, 1 << 30)
                assert resource.prlimit(pid, resource.RLIMIT_NPROC) == (1024, 1024)
                yield
        finally:
            upstream.shutdown()


# Substitute arbitrary code for Codex. Exercise the boundary without relying
# on Codex tool policy or on a model choosing to attempt the attacks.
PROBE = r"""#!/usr/bin/python3 -I
import errno, json, os, socket, sys
from pathlib import Path
assert not any(k.startswith(("GITHUB_", "ACTIONS_", "PROXY_", "OPENAI_")) for k in os.environ)
assert not Path("/snapshot/.git").exists()
assert not Path("link").is_symlink()
assert not Path("untracked").exists()
assert not Path("/var/run/docker.sock").exists()
assert not Path("/host-secret").exists()
for p in ("/tools/worker.py", "/snapshot/action.yml", "/etc/passwd"):
    try:
        open(p, "a").close()
    except OSError as err:
        assert err.errno in (errno.EROFS, errno.EACCES)
    else:
        raise RuntimeError("unexpected write access")
with socket.socket() as s:
    assert s.connect_ex(("192.0.2.1", 443)) == errno.ENETUNREACH
with socket.socket(socket.AF_UNIX) as s:
    s.connect("/model.sock")
    s.sendall(b"GET /shutdown HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
    assert b" 403 " in s.recv(512)
with socket.socket(socket.AF_UNIX) as s:
    s.connect("/model.sock")
    body = b'{"model":"gpt-5.4","input":[],"tools":[{"type":"web_search"}]}'
    s.sendall(b"POST /v1/responses HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    assert b" 403 " in s.recv(512)
if json.loads(Path("/tools/job.json").read_text())["profile"] == ":workspace":
    Path("action.yml").write_text("modified\n")
else:
    assert not os.access("action.yml", os.W_OK)
print("::error::untrusted stdout")
print("::error::untrusted stderr", file=sys.stderr)
Path("/tmp/message").write_text("PROBE_OK\npatch-file=fake")
"""


class Tests(unittest.TestCase):
    def test_oidc(self):
        env = {
            "GITHUB_OIDC": "true",
            "OIDC_AUDIENCE": "aud",
            "PROVIDER_ID": "idp",
            "ACCOUNT_ID": "sa",
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://example.test",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": SECRET,
        }
        token, args = runner.authentication(env)
        self.assertEqual(token, SECRET)
        self.assertNotIn(SECRET, " ".join(args))
        for override in [{"PROXY_KEY": SECRET}, {"ACCOUNT_ID": ""}, {"GITHUB_OIDC": "false"}]:
            with self.assertRaises(runner.Failure):
                runner.authentication(env | override)
        with self.assertRaises(runner.Failure):
            runner.authentication(
                {"GITHUB_OIDC": "false", "PROXY_KEY": SECRET, "ENDPOINT_OVERRIDE": "https://example.test"}
            )

    def test_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = fixture(root, ":read-only")
            self.assertEqual(list((root / "snapshot").iterdir()), [root / "snapshot/action.yml"])
            self.assertNotIn(SECRET, (root / "tools/job.json").read_text())
            self.assertNotIn(SECRET, str(runner.worker_args(root, "test")))
            for name in ("../host-secret", "/etc/passwd", ".git/config", "a/../b"):
                with self.assertRaises(runner.Failure):
                    runner.relative(name)
            with self.assertRaises(runner.Failure):
                runner.export(b'{"message":"hi","patch":"YQ=="}', env)

    @unittest.skipUnless(os.environ.get("TEST_DOCKER") == "1", "Linux Docker integration is opt-in")
    def test_docker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = fixture(root, ":read-only")
            runner.install(root, platform.machine())
            docker = ["/usr/bin/docker", "--config", str(root), "--host", "unix:///var/run/docker.sock"]
            with mock_proxy(root):
                self.exercise_worker(root, env, docker)

    def exercise_worker(self, root, env, docker):
        job = root / "tools/job.json"
        for profile in (":read-only", ":workspace"):
            job.write_text(json.dumps(json.loads(job.read_text()) | {"profile": profile}))
            data = json.loads(runner.run_worker(root, docker))
            self.assertEqual(data["message"], "STREAM_OK")
            if profile == ":workspace":
                self.assertIn(b"-original\n+edited", base64.b64decode(data["patch"]))
            else:
                self.assertEqual(data["patch"], "")
            self.assertEqual((root / "live/action.yml").read_text(), "original\n")
        binary = root / "tools/codex"
        binary.write_text(PROBE)
        for profile in (":read-only", ":workspace"):
            job.write_text(json.dumps(json.loads(job.read_text()) | {"profile": profile}))
            data = runner.run_worker(root, docker)
            self.assertEqual(json.loads(data)["message"], "PROBE_OK\npatch-file=fake")
            runner.export(data, env | {"PROFILE": profile})
            self.assertEqual((root / "live/action.yml").read_text(), "original\n")
        (patch,) = root.glob("*.patch")
        self.assertIn("-original\n+modified", patch.read_text())
        lines = (root / "output").read_text().splitlines()
        self.assertEqual(lines[0], "final-message<<" + lines[3])
        self.assertEqual(lines[4], "patch-file=" + str(patch))

        # Simulate interruption while the container has a live child.
        binary.write_text("#!/bin/sh\nsleep 30 &\nwait\n")
        suffix = runner.secrets.token_hex(16)
        previous = signal.signal(signal.SIGALRM, runner.cancel)
        signal.alarm(3)
        try:
            with (
                replace.object(runner.secrets, "token_hex", return_value=suffix),
                self.assertRaisesRegex(runner.Failure, "cancelled"),
            ):
                runner.run_worker(root, docker)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
        remaining = subprocess.check_output(docker + ["ps", "-aq", "--filter", "name=codex-" + suffix])
        self.assertEqual(remaining, b"")


if __name__ == "__main__":
    unittest.main()
