"""A fake OpenAI-compatible streaming server for the client tests: it remembers prompts like a prefix cache, so a
repeated prompt answers faster, and it can be told to fail."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeLLM(BaseHTTPRequestHandler):
    prefill_s = 0.05          # first token after this, unless the prompt was seen before
    cached_prefill_s = 0.005
    token_s = 0.002
    status = 200              # answer with this status instead of streaming
    fail_after = None         # stream this many tokens, then an error event the way vLLM sends one
    cut_after = None          # stream this many tokens, then close the connection: no usage, no [DONE]
    keepalive_s = 0           # send only keep-alive comments for this long before the first token, as gateways do
    first_chunk = None        # send this raw data line before the tokens
    usage = None              # send this as the usage of every answer instead of the real counts
    metrics_cut = False       # /metrics promises more bytes than it sends, like a pod that dies mid-answer
    seen: set = set()
    bodies: list = []
    lock = threading.Lock()

    def do_POST(self):                                         # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with FakeLLM.lock:
            FakeLLM.bodies.append(body)
            prompt = json.dumps(body["messages"])
            hit = prompt in FakeLLM.seen
            FakeLLM.seen.add(prompt)
        if FakeLLM.status != 200:
            data = b'{"error": "overloaded"}'
            self.send_response(FakeLLM.status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        time.sleep(FakeLLM.cached_prefill_s if hit else FakeLLM.prefill_s)
        until = time.monotonic() + FakeLLM.keepalive_s
        while time.monotonic() < until:
            self.wfile.write(b": keep-alive\n\n")
            time.sleep(0.05)
        tokens = body["max_tokens"]
        if FakeLLM.first_chunk is not None:
            self.wfile.write(b"data: " + FakeLLM.first_chunk + b"\n\n")
        for i in range(tokens):
            if FakeLLM.fail_after is not None and i == FakeLLM.fail_after:
                error = {"error": {"message": "Internal server error", "type": "InternalServerError", "param": None, "code": 500}}
                self.wfile.write(b"data: " + json.dumps(error).encode() + b"\n\ndata: [DONE]\n\n")
                return
            if FakeLLM.cut_after is not None and i == FakeLLM.cut_after:
                return
            chunk = {"choices": [{"index": 0, "delta": {"content": f"tok{i} "}}]}
            self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
            self.wfile.flush()
            time.sleep(FakeLLM.token_s)
        prompt_tokens = sum(len(m["content"].split()) for m in body["messages"])
        usage = {"choices": [], "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": tokens,
                                          "prompt_tokens_details": {"cached_tokens": prompt_tokens if hit else 0}}}
        if FakeLLM.usage is not None:
            usage["usage"] = FakeLLM.usage
        self.wfile.write(b"data: " + json.dumps(usage).encode() + b"\n\ndata: [DONE]\n\n")

    def do_GET(self):                                          # noqa: N802
        # /metrics in vLLM's format: every prompt is a cache query of 100 tokens, a repeated one a 100-token hit.
        with FakeLLM.lock:
            served, hits = len(FakeLLM.bodies), len(FakeLLM.bodies) - len(FakeLLM.seen)
        data = (f"vllm:request_success_total{{model_name=\"m\"}} {served}\n"
                f"vllm:prefix_cache_queries_total{{model_name=\"m\"}} {served * 100}\n"
                f"vllm:prefix_cache_hits_total{{model_name=\"m\"}} {hits * 100}\n").encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data) + (500 if FakeLLM.metrics_cut else 0)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class RoomyServer(ThreadingHTTPServer):
    """The standard library listens with a backlog of 5, and a burst of twelve requests already loses some of them to a
    dropped connection (status 0 in a result). The client sends every request at its arrival time, so a test that
    replays a burst needs a server that accepts it."""
    request_queue_size = 128
    daemon_threads = True


def start() -> tuple[ThreadingHTTPServer, str]:
    FakeLLM.seen, FakeLLM.bodies, FakeLLM.status, FakeLLM.fail_after, FakeLLM.first_chunk = set(), [], 200, None, None
    FakeLLM.metrics_cut, FakeLLM.cut_after, FakeLLM.usage, FakeLLM.keepalive_s = False, None, None, 0
    server = RoomyServer(("127.0.0.1", 0), FakeLLM)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"
