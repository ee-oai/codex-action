"""Runs entirely inside Docker. The host treats this process as untrusted."""

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, "/tools")
from relay import relay


def check_isolation():
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    if (
        os.getuid() != 65532
        or int(status["CapBnd"], 16) != 0
        or int(status["Seccomp"]) != 2
        or int(status["NoNewPrivs"]) != 1
        or [name for _, name in socket.if_nameindex()] != ["lo"]
        or any(not os.statvfs(p).f_flag & os.ST_RDONLY for p in ["/", "/tools", "/snapshot"])
    ):
        raise SystemExit(21)


def git(*args):
    return subprocess.check_output(["git", *args])


def main():
    check_isolation()
    job = json.loads(Path("/tools/job.json").read_bytes())
    writable = job["profile"] == ":workspace"
    if writable:
        shutil.copytree("/snapshot", "/tmp/work")
        os.chdir("/tmp/work")
        git("init", "-q")
        git("add", "--force", ".")
        base = git("write-tree").decode().strip()
    else:
        os.chdir("/snapshot")

    Path("/tmp/home").mkdir()
    with relay(("127.0.0.1", 0), "/model.sock") as (_, port):
        # Docker enforces both profiles outside the CLI. Nested bwrap would
        # need additional privileges or changes to the runner's policy.
        args = [
            "/tools/codex",
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--sandbox",
            "danger-full-access",
            "--ignore-user-config",
            "-c",
            'approval_policy="never"',
            "-c",
            'web_search="disabled"',
            "-c",
            'model_provider="bridge"',
            "-c",
            'model_providers.bridge.name="Action proxy"',
            "-c",
            f'model_providers.bridge.base_url="http://127.0.0.1:{port}/v1"',
            "-c",
            'model_providers.bridge.wire_api="responses"',
            "--output-last-message",
            "/tmp/message",
        ]
        if job["model"]:
            args.append("--model=" + job["model"])
        result = subprocess.run(
            [*args, "-"], input=job["prompt"].encode(), stdout=subprocess.DEVNULL, check=False
        )
        if result.returncode:
            raise SystemExit(22)

    patch = b""
    if writable:
        git("add", "--all")
        patch = git("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", base)
    print(
        json.dumps({"message": Path("/tmp/message").read_text(), "patch": base64.b64encode(patch).decode()})
    )


if __name__ == "__main__":
    main()
