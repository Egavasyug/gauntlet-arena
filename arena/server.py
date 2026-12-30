"""The public page, the read-only API, and the one guarded write: POST /trial."""
import hashlib
import hmac
import json
import os
import queue
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import trials

HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/arena.js": ("arena.js", "text/javascript; charset=utf-8"),
          "/arena.css": ("arena.css", "text/css; charset=utf-8")}
PUBLIC_FIELDS = ("trial_id", "at", "contender", "model", "verdict", "blockers", "failure", "seen_before", "quality",
                 "depth", "depth_context_chars", "speed_tps", "window", "round", "rematch_of", "coach", "declared", "cost", "ring", "gauntlet",
                 "manifest_sha256", "bundle_sha256")


class Limit:
    """One shared counter per window. Per-visitor limits would trust a header a caller can fake."""

    def __init__(self, most, seconds):
        self.most, self.seconds, self.start, self.used = most, seconds, 0.0, 0
        self.lock = threading.Lock()

    def ok(self):
        with self.lock:
            now = time.monotonic()
            if now - self.start >= self.seconds:
                self.start, self.used = now, 0
            self.used += 1
            return self.used <= self.most


class Arena:
    def __init__(self, config, store, ring_for, token_sha256):
        self.config, self.store, self.ring_for, self.token_sha256 = config, store, ring_for, token_sha256
        self.waiting = queue.Queue()
        self.jobs, self.lock = {}, threading.Lock()  # Trials asked for since the last start.
        self.reads, self.writes = Limit(600, 60), Limit(10, 60)
        threading.Thread(target=self.work, daemon=True).start()

    def may_write(self, token):
        # Only the token's hash is stored here, so reading this Sprite's disk doesn't reveal the token.
        given = hashlib.sha256((token or "").encode()).hexdigest()
        return bool(self.token_sha256) and hmac.compare_digest(given, self.token_sha256)

    def ask(self, contender):
        """Queue a trial. Returns (HTTP status, reply)."""
        if contender not in [c["name"] for c in self.config["contenders"]]:
            return 400, {"error": "unknown contender", "contenders": [c["name"] for c in self.config["contenders"]]}
        with self.lock:
            pending = [j for j in self.jobs.values() if j["state"] in ("queued", "running")]
            used = self.used_today()
            if used >= self.config.get("daily_trials", 12):
                return 429, {"error": "today's trials are used up"}
            if len(pending) >= 3:
                return 429, {"error": "three trials are already waiting"}
            trial_id = trials.new_id()
            self.jobs[trial_id] = {"trial_id": trial_id, "contender": contender, "state": "queued",
                                   "stage": "Waiting for the ring", "day": time.strftime("%Y-%m-%d", time.gmtime())}
        self.waiting.put(trial_id)
        return 202, {"trial_id": trial_id, "watch": f"/api/trials/{trial_id}"}

    def used_today(self):
        """Trials recorded today, plus those waiting or running, plus failed starts: they still cost compute."""
        today = time.strftime("%Y-%m-%d", time.gmtime())
        return sum(e["at"].startswith(today) for e in self.store.all()) + sum(
            j["state"] in ("queued", "running") or (j["state"] == "failed" and j["day"] == today)
            for j in self.jobs.values())

    def room_today(self):
        """May the coach order a rematch? The current round counts as running, so it is included."""
        with self.lock:
            return self.used_today() < self.config.get("daily_trials", 12)

    def pick(self, latest):
        """The coach's answer to "which model should I use?": the fastest of those that met every level."""
        labels = {c["name"]: c.get("label", c["name"]) for c in self.config["contenders"]}
        passed = [e for name, e in latest.items() if name in labels and e["verdict"] == "GLOVED"]
        best = max(passed, key=lambda e: e["speed_tps"] or 0, default=None)
        return best and {"label": labels[best["contender"]], "window": best.get("window"), "speed_tps": best["speed_tps"],
                         "trial_id": best["trial_id"]}

    def work(self):
        while True:
            job = self.jobs[self.waiting.get()]
            job["state"] = "running"
            keep_awake("30m")
            try:
                trials.run_match(self.config, self.store, job["contender"], self.ring_for, job["trial_id"],
                                 stage=lambda text: job.update(stage=text), may_go_on=self.room_today)
                job.update(state="done", stage="Verdict signed")
            except Exception as error:
                # Details go to the private log. The page only learns that the trial failed to run.
                print(f"trial {job['trial_id']} failed: {type(error).__name__}: {error}", flush=True)
                job.update(state="failed", stage="This round could not run, so it has no verdict.")
            if self.waiting.empty():
                keep_awake(None)

    def board(self):
        """Newest verdict per contender. No blended rank: the Gauntlet reports three separate axes."""
        entries = self.store.all()
        latest = {e["contender"]: e for e in entries}
        with self.lock:
            live = [{k: j[k] for k in ("trial_id", "contender", "state", "stage")}
                    for j in self.jobs.values() if j["state"] != "done"]
        return {
            "contenders": [{"name": c["name"], "label": c.get("label", c["name"]),
                            "trials": sum(e["contender"] == c["name"] for e in entries),
                            "latest": public(latest[c["name"]]) if c["name"] in latest else None}
                           for c in self.config["contenders"]],
            "recent": [public(e) for e in entries[-20:][::-1]], "live": live[-5:],
            "pick": self.pick(latest), "public_key": self.store.public_key, "repo": self.config.get("repo_url"),
            "staging": bool(self.config.get("staging"))}


def public(entry):
    shown = {k: entry.get(k) for k in PUBLIC_FIELDS}
    receipts = entry.get("receipts") or {}
    shown["receipts"] = {name: r.get("status") for name, r in receipts.items()}
    shown["github_url"] = (receipts.get("github") or {}).get("url")
    shown["similar"] = [{k: s.get(k) for k in ("trial_id", "match", "failure", "contender")}
                        for s in (entry.get("memory") or {}).get("similar", [])[:3]]
    return shown


def keep_awake(period):
    """Background work alone doesn't stop a Sprite from sleeping, so hold a lease during trials."""
    try:
        subprocess.run(["sprite-env", "keep-awake", *(["--for", period] if period else ["--release"])],
                       capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def make_server(arena, port, host="127.0.0.1"):
    static = {}
    for path, (name, kind) in STATIC.items():
        with open(os.path.join(trials.ROOT, "web", name), "rb") as handle:
            static[path] = (handle.read(), kind)

    class Handler(BaseHTTPRequestHandler):
        timeout = 20
        server_version, sys_version = "arena", ""

        def log_message(self, *args):
            pass

        def reply(self, status, body, kind="application/json", extra=None):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            for name, value in {**HEADERS, "Content-Type": kind, "Content-Length": str(len(data)),
                                "Cache-Control": "no-cache", **(extra or {})}.items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in static:
                return self.reply(200, *static[path])
            if path == "/healthz":
                return self.reply(200, {"ok": True})
            if not arena.reads.ok():
                return self.reply(429, {"error": "too many requests"}, extra={"Retry-After": "60"})
            if path == "/api/board":
                return self.reply(200, arena.board())
            if path == "/arena.pub":
                return self.reply(200, (arena.store.public_key + "\n").encode(), "text/plain; charset=utf-8")
            # Trial IDs have one exact shape, so no visitor text ever reaches a file path.
            match = re.fullmatch(r"/(api/trials|evidence)/(\d{4}-\d{6}-[0-9a-f]{4})(\.zip)?", path)
            if match and bool(match[3]) == (match[1] == "evidence"):
                if match[3] and os.path.exists(arena.store.bundle_path(match[2])):
                    with open(arena.store.bundle_path(match[2]), "rb") as handle:
                        return self.reply(200, handle.read(), "application/zip", {
                            "Content-Disposition": f'attachment; filename="trial-{match[2]}.zip"'})
                if not match[3]:
                    entry = next((e for e in arena.store.all() if e["trial_id"] == match[2]), None)
                    if entry:
                        return self.reply(200, {"state": "done", **public(entry)})
                    job = arena.jobs.get(match[2])
                    if job:
                        return self.reply(200, {k: job[k] for k in ("trial_id", "contender", "state", "stage")})
            return self.reply(404, {"error": "not found"})

        do_HEAD = do_GET

        def do_POST(self):
            self.close_connection = True
            if self.path != "/trial":
                return self.reply(404, {"error": "not found"})
            if not arena.writes.ok():
                return self.reply(429, {"error": "too many requests"}, extra={"Retry-After": "60"})
            if not arena.may_write(self.headers.get("X-Arena-Token")):
                return self.reply(401, {"error": "a trial token is needed"})
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 < size <= 1000:
                    raise ValueError
                contender = json.loads(self.rfile.read(size))["model"]
                if type(contender) is not str:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self.reply(400, {"error": 'send {"model": "<contender name>"}'})
            return self.reply(*arena.ask(contender))

    return ThreadingHTTPServer((host, port), Handler)
