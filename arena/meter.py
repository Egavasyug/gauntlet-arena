"""A small loopback proxy that sits between gauntlet.py and the model.

Why it exists: gauntlet.py must run unmodified, but an arena also needs the raw
prompts, the raw answers, token counts, seconds and dollars. The meter forwards
each call untouched and writes one line per call. It is also the budget guard:
it refuses other models, other paths, and any call past the trial's limits.
"""
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_REPLY_BYTES = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # A model endpoint has no business sending the prompt elsewhere.


class Meter:
    def __init__(self, upstream, model, log_path, max_calls=16, max_total_tokens=1_000_000, timeout=180):
        self.upstream = upstream.rstrip("/")
        self.model = model
        self.log_path = log_path
        self.max_calls = max_calls
        self.max_total_tokens = max_total_tokens
        self.timeout = timeout
        self.calls = 0
        self.tokens = 0
        self.lock = threading.Lock()
        self.opener = urllib.request.build_opener(_NoRedirect)
        meter = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                if size > 8 * 1024 * 1024:
                    return self.reply(413, {"error": "request too large"})
                raw = self.rfile.read(size)
                if self.path != "/v1/chat/completions":
                    return self.reply(404, {"error": "only chat completions are allowed"})
                status, body = meter.forward(raw)
                self.reply(status, body)

            def reply(self, status, body):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        # Port 0 asks the system for any free port, so parallel trials never collide.
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def forward(self, raw):
        # gauntlet.py calls one probe at a time; the lock keeps the log in that order.
        with self.lock:
            try:
                request = json.loads(raw)
            except ValueError:
                return 400, {"error": "bad JSON"}
            if type(request) is not dict or request.get("model") != self.model:
                return 403, {"error": "this ring only talks to its own contender"}
            if self.calls >= self.max_calls or self.tokens >= self.max_total_tokens:
                return 429, {"error": "trial budget reached"}
            self.calls += 1
            started = time.time()
            status, body = self.send(raw)
            seconds = time.time() - started
            try:
                reply = json.loads(body)
            except ValueError:
                reply = {"unparsed": body.decode("utf-8", "replace")[:4000]}
            usage = reply.get("usage") if type(reply) is dict else None
            usage = usage if type(usage) is dict else {}
            for name in ("prompt_tokens", "completion_tokens"):
                count = usage.get(name)
                if type(count) is int and count > 0:
                    self.tokens += count
            with open(self.log_path, "a", encoding="utf-8") as log:
                log.write(json.dumps({"n": self.calls, "status": status, "seconds": round(seconds, 4),
                                      "request": request, "reply": reply}) + "\n")
            return status, body

    def send(self, raw):
        call = urllib.request.Request(self.upstream + "/chat/completions", data=raw,
                                      headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(call, timeout=self.timeout) as response:
                return response.status, response.read(MAX_REPLY_BYTES)
        except urllib.error.HTTPError as error:
            return error.code, error.read(4096)
        except Exception as error:
            return 502, json.dumps({"error": "contender unreachable: " + type(error).__name__}).encode()


def totals(exchanges, price=None):
    """Tokens, seconds and dollars for a list of logged calls.

    Dollars come from the provider's own figure if it sends one, else from a
    declared price. With neither, the answer is None, never a guess of zero.
    """
    tokens_in = tokens_out = 0
    seconds = 0.0
    reported, saw_cost, missing = 0.0, False, 0
    for call in exchanges:
        seconds += call.get("seconds") or 0
        reply = call.get("reply")
        usage = reply.get("usage") if type(reply) is dict else None
        if type(usage) is not dict:
            missing += 1
            continue
        tokens_in += usage.get("prompt_tokens") or 0
        tokens_out += usage.get("completion_tokens") or 0
        if type(usage.get("cost")) in (int, float):
            reported += usage["cost"]
            saw_cost = True
        elif price is None:
            missing += 1
    if saw_cost and not missing:
        usd, basis = round(reported, 6), "reported by the provider"
    elif price:
        usd = round((tokens_in * price["in"] + tokens_out * price["out"]) / 1e6, 6)
        basis = price.get("basis", "declared price")
        if missing:
            basis += f"; {missing} call(s) had no token count"
    else:
        usd, basis = None, "unknown: no price given"
    return {"calls": len(exchanges), "tokens_in": tokens_in, "tokens_out": tokens_out,
            "seconds": round(seconds, 2), "usd": usd, "usd_basis": basis}
