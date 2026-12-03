"""Runner-side gateway for the pinned CLI's text and local function calls."""

import http.client
import json
import socket
import sys

MAX_REQUESTS = 16
MAX_BODY = 512 * 1024
MAX_HEADERS = 16 * 1024
MAX_OUTPUT_TOKENS = 4096


def require(condition):
    if not condition:
        raise ValueError("Unexpected Responses request")


def unique_fields(pairs):
    obj = dict(pairs)
    # Never resolve schema references, including references nested in parameters.
    require(len(obj) == len(pairs) and not any(key.startswith("$") for key in obj))
    return obj


def fields(obj, strings, **others):
    types = dict.fromkeys(strings.split(), str) | others
    require(isinstance(obj, dict) and all(k in types and type(v) is types[k] for k, v in obj.items()))


def check_item(item):
    kind = item["type"]
    if kind == "message":
        fields(item, "type id role phase status", content=list)
        require(item["role"] in ("developer", "system", "user", "assistant"))
        blocks = item["content"]
        allowed = ("input_text", "output_text")
    elif kind == "reasoning":
        for optional in ("content", "encrypted_content"):
            if item.get(optional) is None:
                item.pop(optional, None)
        fields(item, "type id status encrypted_content", summary=list, content=list)
        blocks = item["summary"] + item.get("content", [])
        allowed = ("summary_text", "reasoning_text")
    elif kind == "function_call":
        fields(item, "type id status name namespace call_id arguments")
        require({"name", "call_id", "arguments"} <= item.keys())
        return
    elif kind == "function_call_output":
        fields(item, "type id status call_id output")
        require({"call_id", "output"} <= item.keys())
        return
    else:
        raise ValueError("Unsupported input item")
    for block in blocks:
        fields(block, "type text")
        require(block["type"] in allowed and "text" in block)


def check_tool(tool):
    functions = [tool]
    if tool["type"] == "namespace":
        fields(tool, "type name description", tools=list)
        functions = tool["tools"]
    for fn in functions:
        fields(fn, "type name description", strict=bool, parameters=dict)
        require(fn["type"] == "function" and "name" in fn)


def rebuild(raw, model):
    req = json.loads(raw, object_pairs_hook=unique_fields)
    require(
        isinstance(req, dict)
        and req.keys()
        <= {
            "model",
            "stream",
            "store",
            "input",
            "instructions",
            "tools",
            "tool_choice",
            "parallel_tool_calls",
            "reasoning",
            "include",
            "prompt_cache_key",
            "client_metadata",
        }
    )
    require(req["model"] == model and req.get("store", False) is False)
    items, tools = req["input"], req.get("tools", [])
    require(isinstance(items, list) and isinstance(tools, list))
    for item in items:
        check_item(item)
    for tool in tools:
        check_tool(tool)
    # Do not copy metadata, cache keys or arbitrary top-level options.
    body = {
        "model": model,
        "input": items,
        "tools": tools,
        "stream": True,
        "store": False,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "tool_choice": "auto",
        "include": ["reasoning.encrypted_content"],
    }
    if "instructions" in req:
        require(isinstance(req["instructions"], str))
        body["instructions"] = req["instructions"]
    encoded = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    require(len(encoded) <= MAX_BODY)
    return encoded


def read_request(src, model):
    # Accept a single fixed-length HTTP request. Never reuse this connection
    # or pass any of its raw headers or framing to the upstream client.
    require(src.readline(64) == b"POST /v1/responses HTTP/1.1\r\n")
    remaining, length = MAX_HEADERS, None
    while True:
        line = src.readline(remaining + 1)
        remaining -= len(line)
        require(remaining >= 0 and line.endswith(b"\r\n"))
        if line == b"\r\n":
            break
        name, sep, value = line[:-2].partition(b":")
        require(sep and name and name.strip() == name)
        name = name.lower()
        require(name not in (b"transfer-encoding", b"content-encoding"))
        if name == b"content-length":
            require(length is None and value.strip().isdigit())
            length = int(value)
    require(length is not None and 0 < length <= MAX_BODY)
    raw = src.read(length)
    require(len(raw) == length)
    return rebuild(raw, model)


def forward(client, port, body):
    upstream = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        upstream.request("POST", "/v1/responses", body, {"Content-Type": "application/json"})
        print("Gateway forwarded request to runner proxy.", flush=True)
        response = upstream.getresponse()
        print(f"Runner proxy returned HTTP {response.status:d}.", flush=True)
        mime = "text/event-stream" if response.status == 200 else "application/json"
        client.sendall(
            f"HTTP/1.1 {response.status} Response\r\nContent-Type: {mime}\r\nConnection: close\r\n\r\n".encode()
        )
        while chunk := response.read1(65536):
            client.sendall(chunk)
    finally:
        upstream.close()


def serve(listener, port, model):
    # Stdout reaches the Actions log. Only emit fixed text and integers.
    print("Gateway ready.", flush=True)
    # One request at a time, including the full streamed response. Charge
    # invalid attempts too. Never retry a POST or overlap abandoned requests.
    for attempt in range(1, MAX_REQUESTS + 1):
        client, _ = listener.accept()
        with client, client.makefile("rb") as src:
            print(f"Gateway received connection {attempt}.", flush=True)
            client.settimeout(30)
            try:
                body = read_request(src, model)
            except (ValueError, TypeError, KeyError, RecursionError, OSError):
                print("Gateway rejected request locally.", flush=True)
                client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                continue
            # On transport failure exit and close the listener. The upstream
            # may still be processing a request whose client disconnected.
            forward(client, port, body)
    print("Gateway connection limit reached.", flush=True)


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as listener:
        try:
            serve(listener, int(sys.argv[2]), sys.argv[3])
        except (OSError, http.client.HTTPException):
            print("Gateway stopped after a transport error.", flush=True)
            sys.exit(1)
