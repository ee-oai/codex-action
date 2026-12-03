# Isolated Codex worker (Linux prototype)

This opt-in sub-action runs one prompt on a disposable GitHub-hosted Ubuntu VM.
It leaves the root action and the runner account unchanged. Use a trusted,
pinned copy of the action. Never load the launcher from an untrusted PR.

## Example

Replace `OWNER` and `REVIEWED_COMMIT_SHA` with the repository owner and a
reviewed revision that contains this sub-action.

```yaml
jobs:
  review:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
      id-token: write
    steps:
      - uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd
        with:
          persist-credentials: false
      - uses: OWNER/codex-action/docker@REVIEWED_COMMIT_SHA
        id: codex
        with:
          github-oidc: "true"
          identity-provider-id: ${{ vars.OPENAI_IDENTITY_PROVIDER_ID }}
          service-account-id: ${{ vars.OPENAI_SERVICE_ACCOUNT_ID }}
          prompt: Summarize the project.
```

Restrict the OpenAI identity mapping to trusted workflow claims. To use an
API key, omit the OIDC inputs and `id-token: write` and supply
`openai-api-key`. The destination is fixed to OpenAI. Supply exactly one of
`prompt` or `prompt-file`. See [the manifest](action.yml) for supported inputs.
There is no setup-only mode, proxy reuse, or arbitrary CLI argument forwarding.

## Isolation

The runner checks the actor using the existing bundled Node helper. The
Python launcher fetches checksum-pinned Linux binaries from Codex 0.172.0.
It starts a fresh Responses proxy on host loopback and passes its credential
on stdin. A gateway on the runner checks requests arriving over the Unix
socket before sending them to the proxy.

```text
Docker worker                           Runner VM
Codex → loopback relay → /model.sock → gateway → loopback proxy → OpenAI
```

The launcher starts a digest-pinned image with `--network=none`, a separate
non-root UID, no Linux capabilities, no new privileges, and a read-only root
filesystem. The worker checks these restrictions and seccomp before starting
Codex. Docker provides the sandbox. Inside it, the CLI uses
`--sandbox danger-full-access` to avoid nesting Bubblewrap or changing host
settings. Never run the worker command directly on the host.

Only the snapshot, worker tools and model socket are bind-mounted, all
read-only. A read-only socket mount still permits requests. Docker gets no
job credentials. The launcher captures worker output without forwarding
untrusted logs to GitHub's workflow-command parser. It removes the worker
and stops the proxy on normal exit and handled cancellation. A forced runner
shutdown can interrupt cleanup. Use a disposable VM.

## Model access and limits

Set `model` in the trusted workflow. It defaults to `gpt-5.4`. The gateway
rebuilds each `POST /v1/responses` for that model and discards worker headers
and metadata. It permits text, reasoning history and local function calls,
including functions grouped in a namespace. Hosted tools, remote MCP servers,
image and file inputs, stored response references and background jobs are
unsupported. Requests with unknown top-level options fail closed.

Each invocation permits 16 connection attempts, including rejected requests.
Each connection handles at most one request. The gateway streams one response
at a time, with limits of 16 KiB of request headers, 512 KiB of JSON and
4,096 output tokens per request. It requests `store: false`. These limits
can interrupt long sessions. They do not enforce a dollar ceiling.

The gateway logs connection attempts, local rejections, forwarding and the
runner proxy's HTTP status. That status alone cannot confirm a completed
model response. The gateway never logs headers, bodies or error text.

Linux `prlimit` caps the gateway's address space at 256 MiB and the proxy's
at 1 GiB. The proxy cannot create more threads when its real user ID has
1,024 tasks. Other runner processes under that user count toward the limit.

## Files and outputs

The snapshot contains regular files from Git `HEAD`, including executable
bits. It excludes Git metadata, symlinks, submodules, untracked files and
uncommitted edits. Git LFS files remain pointers. `prompt-file` must name a
file in this snapshot. Limits include 50,000 entries and 256 MiB of file data.

- `:read-only` (default) gives Codex a read-only repository and private scratch space.
- `:workspace` lets Codex edit a disposable copy. Changes are returned as a
  Git patch at `steps.codex.outputs.patch-file` in runner temp. The action
  never applies the patch to the live checkout. Ignored new files are omitted.

Treat the patch and `steps.codex.outputs.final-message` as untrusted. Pass
messages through environment variables instead of interpolating them into
shell scripts. Review patches in a separate job without model credentials
before applying them. The encoded result is capped at 4 MiB and the final
message at 128 KiB.

## Remaining trust

The launcher, job steps, checkout metadata, Docker daemon and host kernel
are trusted. Other host processes can bypass the gateway by connecting to the
loopback proxy. Any worker process can send repository text to the approved
model, consume the invocation's allowance or forge action outputs. Never
include secrets in the snapshot or prompt.

## Tests

```sh
python3 -IB docker/test_gateway.py
python3 -IB docker/test_worker.py
TEST_DOCKER=1 python3 -IB docker/test_worker.py
```

The first command sends hostile requests directly to the gateway. All tests
use Python 3.11+. The last command needs Linux, Git, curl, prlimit and a local Docker
daemon. It downloads the pinned releases and uses a mock upstream with a
synthetic key. It exercises the real CLI and proxy, replaces the CLI with
a hostile worker under both profiles, and checks container removal on timeout.
It does not exercise live OIDC.
