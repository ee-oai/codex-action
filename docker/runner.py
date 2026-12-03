"""Trusted Linux launcher. Neither the live checkout nor job secrets enter Docker."""

import base64
import hashlib
import json
import os
import platform
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_MODEL = "gpt-5.4"

IMAGE = "buildpack-deps:bookworm-scm@sha256:c1074fbc2283024832adb97a9dab3f7717bbbb49e606cd00ccbfcdcb4ca92c8d"
RELEASE = "https://github.com/openai/codex/releases/download/rust-v0.172.0"
DIGESTS = {
    "x86_64": {
        "codex": "a2342a8f7f68f088be30620ccfe9cb84162c93a6b56177855961cda3ed6be392",
        "codex-responses-api-proxy": "f31f63ef5d5237acd1b2c1c9ed8e53143335b8c172c7e17b2efca48af5c049ab",
    },
    "aarch64": {
        "codex": "0b99526c185a4425fe96a2214fb7b6a6a7f7c1471883b7afbebe97e15e83e79e",
        "codex-responses-api-proxy": "a1b920d73eff866e8192a7a6c01560b55a752438bfc9823544145039832d8d2f",
    },
}
CLEAN = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
MAX_RESULT = 4 * 1024 * 1024


class Failure(Exception):
    """Only fixed, trusted diagnostics are safe for GitHub workflow logs."""


def authentication(env):
    if env.get("ENDPOINT_OVERRIDE"):
        raise Failure("The isolated action does not support endpoint overrides.")
    key = env.get("PROXY_KEY")
    provider, account = env.get("PROVIDER_ID"), env.get("ACCOUNT_ID")
    if env.get("GITHUB_OIDC") == "true":
        token = env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
        url = env.get("ACTIONS_ID_TOKEN_REQUEST_URL")
        audience = env.get("OIDC_AUDIENCE")
        if key or not all([token, url, provider, account, audience]):
            raise Failure("OIDC needs id-token: write, both IDs, an audience and no API key.")
        return token, [
            "--github-oidc",
            "--oidc-audience=" + audience,
            "--identity-provider-id=" + provider,
            "--service-account-id=" + account,
            "--github-oidc-request-url=" + url,
        ]
    if env.get("GITHUB_OIDC") != "false" or not key or account or provider:
        raise Failure("Choose github-oidc or supply an API key without OIDC IDs.")
    return key, []


def install(root, arch):
    for name, expected in DIGESTS[arch].items():
        artifact = f"{name}-{arch}-unknown-linux-musl"
        archive = root / "release.tar.gz"
        subprocess.run(
            [
                "curl",
                "-q",
                "-fsSL",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--max-time",
                "180",
                "--max-filesize",
                "180000000",
                "-o",
                archive,
                f"{RELEASE}/{artifact}.tar.gz",
            ],
            check=True,
            cwd=root,
            env=CLEAN,
            stderr=subprocess.DEVNULL,
        )
        with archive.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != expected:
                raise Failure("Release checksum mismatch.")
        target = root / ("tools/codex" if name == "codex" else "proxy")
        with tarfile.open(archive) as tar, tar.extractfile(artifact) as src, target.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        target.chmod(0o755)
        archive.unlink()


def relative(name):
    if any(p.lower() in ("", ".", "..", ".git") for p in name.split("/")):
        raise Failure("Unsafe snapshot path.")
    return Path(name)


def snapshot(repo, dest):
    # Read committed blobs directly. Never walk checkout links or run checkout
    # filters, hooks, submodules or external diff drivers on the runner.
    git = ["git", "--no-replace-objects", "-C", str(repo)]
    env = dict(CLEAN, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_ALLOW_PROTOCOL="")
    limit = 16 * 1024 * 1024
    with subprocess.Popen(
        git + ["ls-tree", "-rz", "HEAD"], env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as listing:
        try:
            tree = listing.stdout.read(limit + 1)
            if len(tree) > limit or listing.wait():
                raise Failure("Oversized or unreadable Git tree.")
        finally:
            if listing.poll() is None:
                listing.kill()
    if tree.count(b"\0") > 50000:
        raise Failure("Too many files in snapshot.")
    remaining = 256 * 1024 * 1024
    dest.mkdir(mode=0o755)
    with subprocess.Popen(
        git + ["cat-file", "--batch"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        try:
            for entry in tree.split(b"\0")[:-1]:
                meta, name = entry.split(b"\t", 1)
                mode, _, oid = meta.split()
                if mode not in (b"100644", b"100755"):
                    continue
                target = dest / relative(os.fsdecode(name))
                target.parent.mkdir(parents=True, exist_ok=True)
                proc.stdin.write(oid + b"\n")
                proc.stdin.flush()
                actual, kind, size = proc.stdout.readline().split()
                size = int(size)
                if actual != oid or kind != b"blob" or not 0 <= size <= remaining:
                    raise Failure("Invalid or oversized snapshot.")
                remaining -= size
                with target.open("xb") as dst:
                    dst.write(proc.stdout.read(size))
                if proc.stdout.read(1) != b"\n":
                    raise Failure("Incomplete Git blob.")
                target.chmod(int(mode, 8) & 0o777)
        finally:
            proc.kill()


def stage(root, env):
    profile = env["PROFILE"]
    if profile not in (":read-only", ":workspace"):
        raise Failure("Only :read-only and :workspace are supported.")
    prompt, name = env.get("PROMPT"), env.get("PROMPT_FILE")
    if bool(prompt) == bool(name):
        raise Failure("Supply exactly one of prompt or prompt-file.")
    snapshot(env["GITHUB_WORKSPACE"], root / "snapshot")
    if name:
        prompt = (root / "snapshot" / relative(name)).read_text()
    if not prompt.strip() or len(prompt) > 1_000_000:
        raise Failure("Empty or oversized prompt.")
    tools = root / "tools"
    tools.mkdir()
    for script in ["worker.py", "relay.py"]:
        shutil.copyfile(HERE / script, tools / script)
    job = {"profile": profile, "prompt": prompt, "model": env.get("MODEL") or DEFAULT_MODEL}
    (tools / "job.json").write_text(json.dumps(job))


@contextmanager
def proxy(root, credential, args, model):
    info = root / "info.json"
    proc = subprocess.Popen(
        [
            "/usr/bin/prlimit",
            "--as=1073741824",
            "--nproc=1024",
            "--",
            root / "proxy",
            "--server-info",
            info,
            *args,
        ],
        cwd=root,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=dict(CLEAN, HOME=str(root)),
    )
    try:
        with proc.stdin:
            proc.stdin.write(credential.encode() + b"\n")
        deadline = time.monotonic() + 75
        while True:
            if proc.poll() is not None:
                raise Failure(f"Proxy exited during authentication or startup ({proc.returncode}).")
            try:
                port = json.loads(info.read_bytes())["port"]
                break
            except (FileNotFoundError, json.JSONDecodeError):
                if time.monotonic() >= deadline:
                    raise Failure("Proxy startup timed out.")
                time.sleep(0.1)
        sock = root / "model.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(sock))
            listener.listen(4)
            # The parent is mode 0700. Only the socket inode is shared with
            # the worker, which uses a different UID.
            sock.chmod(0o666)
            gateway = subprocess.Popen(
                [
                    "/usr/bin/prlimit",
                    "--as=268435456",
                    "--",
                    sys.executable,
                    "-IB",
                    HERE / "gateway.py",
                    str(listener.fileno()),
                    str(port),
                    model,
                ],
                pass_fds=(listener.fileno(),),
                cwd=root,
                env=CLEAN,
                stdin=subprocess.DEVNULL,
                stdout=None,  # Inherit the job log for fixed gateway diagnostics only.
                stderr=subprocess.DEVNULL,
            )
        try:
            yield
        finally:
            gateway.kill()
            gateway.wait()
    finally:
        proc.kill()
        proc.wait()


def worker_args(root, name):
    if any(c in str(root) for c in ',"\n\r'):
        raise Failure("Unsupported temporary directory.")
    args = [
        "create",
        "--name",
        name,
        "--network=none",
        "--read-only",
        "--user=65532:65532",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--ipc=private",
        "--pids-limit=256",
        "--memory=2g",
        "--memory-swap=2g",
        "--cpus=2",
        "--log-driver=none",
        "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=1g,mode=1777",
    ]
    for item in ("tools", "snapshot", "model.sock"):
        args += ["--mount", f"type=bind,src={root / item},dst=/{item},readonly,bind-recursive=disabled"]
    return args + [
        IMAGE,
        "/usr/bin/env",
        "-i",
        "PATH=/usr/bin:/bin",
        "HOME=/tmp/home",
        "LANG=C.UTF-8",
        "/usr/bin/python3",
        "-IB",
        "/tools/worker.py",
    ]


def run_worker(root, docker):
    name = "codex-" + secrets.token_hex(16)
    opts = {"env": CLEAN, "cwd": root, "stderr": subprocess.DEVNULL}
    created = False
    try:
        subprocess.run(docker + worker_args(root, name), stdout=subprocess.DEVNULL, check=True, **opts)
        created = True
        with subprocess.Popen(docker + ["start", "-a", name], stdout=subprocess.PIPE, **opts) as proc:
            try:
                data = proc.stdout.read(MAX_RESULT + 1)
                if len(data) > MAX_RESULT:
                    raise Failure("Oversized worker result.")
                code = proc.wait()
                if code == 21:
                    raise Failure("Worker isolation checks failed.")
                if code == 22:
                    raise Failure("Codex failed inside the worker.")
                if code:
                    raise Failure(f"Worker failed (exit {code}).")
                return data
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        cleanup = subprocess.run(
            docker + ["rm", "-f", name], check=False, stdout=subprocess.DEVNULL, timeout=10, **opts
        )
        if created and cleanup.returncode:
            raise Failure("Could not remove worker container.")


def export(data, env):
    result = json.loads(data)
    message = result["message"]
    patch = base64.b64decode(result["patch"], validate=True)
    if (
        not isinstance(message, str)
        or len(message.encode()) > 128 * 1024
        or "\0" in message
        or (patch and env["PROFILE"] != ":workspace")
    ):
        raise Failure("Invalid worker result.")
    delimiter = secrets.token_hex(24)
    if delimiter in message:
        raise Failure("Invalid output delimiter.")
    with open(env["GITHUB_OUTPUT"], "a") as output:
        if patch:
            with tempfile.NamedTemporaryFile(dir=env["RUNNER_TEMP"], suffix=".patch", delete=False) as dst:
                dst.write(patch)
            output.write(f"patch-file={dst.name}\n")
        output.write(f"final-message<<{delimiter}\n{message}\n{delimiter}\n")


def cancel(*_):
    raise Failure("Worker cancelled or timed out.")


def main():
    env = os.environ
    arch = platform.machine()
    if (
        sys.platform != "linux"
        or arch not in DIGESTS
        or env.get("HOST_ENVIRONMENT") != "github-hosted"
        or os.getuid() in (0, 65532)
    ):
        raise Failure("Requires a GitHub-hosted Ubuntu VM with Docker.")
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM):
        signal.signal(sig, cancel)
    signal.alarm(1200)
    os.umask(0o022)
    auth = authentication(env)
    with tempfile.TemporaryDirectory(prefix="cdx-", dir=env["RUNNER_TEMP"]) as tmp:
        root = Path(tmp)
        print("Preparing private snapshot and pinned binaries.", flush=True)
        stage(root, env)
        install(root, arch)
        docker = ["/usr/bin/docker", "--config", str(root), "--host", "unix:///var/run/docker.sock"]
        print("Starting runner proxy and isolated worker.", flush=True)
        with proxy(root, *auth, model=env.get("MODEL") or DEFAULT_MODEL):
            data = run_worker(root, docker)
        export(data, env)


if __name__ == "__main__":
    try:
        main()
    except Failure as err:
        sys.exit(str(err))
    except Exception as err:  # noqa: BLE001 - never log untrusted exception text or credentials
        sys.exit(f"Isolated action failed ({type(err).__name__}).")
