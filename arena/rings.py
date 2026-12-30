"""Rings: where a contender's trial runs.

SpriteRing is the real thing: checkpoint a clean template Sprite, fork it, run
the trial in the fork, destroy the fork. The template holds no signing key and
its connectors reach only models, so a contender can't touch the evidence.
LocalRing copies the code to a temporary folder. It is for development, and
every verdict made in one says so.
"""
import base64
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API_VERSION = "2026-12-01"
RING_HOME = "/home/sprite/arena-ring"
GRANTS = ("checkpoint", "fork", "exec", "destroy")  # All the judge may do, and only to labeled rings.


class RingError(Exception):
    pass


def fly_socket(method, path, body=None, timeout=60, address="/.sprite/api.sock"):
    """One call to Fly's control socket, which every Sprite has. Returns the status and the text."""
    connection = http.client.HTTPConnection("sprite-env", timeout=timeout)
    connection.sock = socket.socket(socket.AF_UNIX)
    connection.sock.settimeout(timeout)
    try:
        connection.sock.connect(address)
        connection.request(method, path, None if body is None else json.dumps(body),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8", "replace")
    finally:
        connection.close()


def grant_transport(call=fly_socket):
    """Control rings from inside the judge. Fly's service grants allow it, so there is no key to hold or leak."""
    def checked(method, path, body=None, timeout=60):
        status, text = call(method, path, body, timeout)
        if status >= 400:
            raise RingError(f"Fly answered {status} to {path}: {text[:300]}")
        return text

    def send(method, path, body=None, timeout=60):
        if path.startswith("/sprites?prefix="):
            # The grants double as the list: they name every Sprite this judge may destroy.
            found = json.loads(checked("GET", "/v1/discovery"))
            grants = [g for g in found.get("service_grants") or [] if g.get("service_name") == "sprite.destroy"]
            if not grants:
                raise RingError("the judge has no grant to destroy rings")
            if found.get("service_grants_truncated") or any(g.get("destinations_truncated") for g in grants):
                raise RingError("too many Sprites carry the ring label to check for strays")
            names = {d["name"] for g in grants for d in g.get("destinations") or []}
            return json.dumps({"sprites": [{"name": n} for n in sorted(names) if n.startswith(path.split("=", 1)[1])]})
        parts = path.split("/")
        name, action = parts[2], parts[3] if len(parts) > 3 else ""
        control = f"/v1/sprites/{name}/control/"
        if action == "checkpoints":
            # No grant deletes another Sprite's checkpoint, so the ring deletes its own.
            reply = json.loads(checked("POST", control + "exec",
                                       {"argv": ["sprite-env", "checkpoint", "delete", parts[4]]}, timeout))
            if reply.get("exit_status"):
                raise RingError("checkpoint not deleted: " + str(reply.get("stderr"))[:200])
            return json.dumps(reply)
        if action == "exec":
            body = dict(body)
            body["argv"] = ["sh", "-c", body.pop("command")]
            body.pop("stream", None)
            return checked("POST", control + "exec", body, timeout)
        if method == "POST":
            return checked("POST", control + action, body, timeout)
        if method == "DELETE":
            return checked("POST", control + "destroy", None, timeout)
        # Asking a Sprite to do nothing shows whether it still exists.
        return checked("POST", control + "exec", {"argv": ["true"]}, timeout)
    return send


def flyctl_transport(org, binary="flyctl"):
    """The same calls through an operator's own signed-in flyctl. For staging only."""
    def send(method, path, body=None, timeout=60):
        command = [binary, "sprites", "api", "-o", org, "/v1" + path, "-X", method,
                   "-H", "Sprites-Api-Version: " + API_VERSION, "-H", "Content-Type: application/json"]
        if body is not None:
            command += ["--data-binary", "@-"]
        done = subprocess.run(command, input=None if body is None else json.dumps(body),
                              capture_output=True, text=True, timeout=timeout)
        if done.returncode:
            raise RingError(f"Fly API refused {method} {path}: {done.stdout.strip()[:300]}")
        return done.stdout
    return send


def events(text):
    """Fly answers in one JSON object per line. An error can arrive after a 200."""
    found = [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]
    for event in found:
        if event.get("type") == "error" or ("error" in event and "type" not in event):
            problem = event.get("error")
            raise RingError(problem.get("message", "Fly error") if type(problem) is dict else str(problem))
    return found


class SpriteRing:
    isolation = "forked Sprite (its own virtual machine)"

    def __init__(self, send, template, trial_id):
        self.send, self.template = send, template
        self.name = f"{template}-{trial_id}"
        self.checkpoint = "t-" + trial_id
        self.made = False
        self.destroyed = False

    def sweep(self):
        """Destroy rings left by an earlier crash. Only one trial runs at a time, so any other ring is stray."""
        reply = json.loads(self.send("GET", f"/sprites?prefix={self.template}-") or "{}")
        for name in [s["name"] for s in reply.get("sprites") or []]:
            # Match our own naming exactly: the template and unrelated Sprites are never touched.
            if re.fullmatch(re.escape(self.template) + r"-\d{4}-\d{6}-[0-9a-f]{4}", name):
                if not self.destroy(name):
                    raise RingError(f"a stray ring is still running and must be destroyed first: {name}")

    def destroy(self, name):
        """True only once Fly says the Sprite doesn't exist. A delete reply alone can carry an error."""
        for attempt in range(1, 6):
            for method in ("DELETE", "GET"):
                try:
                    events(self.send(method, f"/sprites/{name}"))
                except Exception as error:
                    # Fly's own words for "gone". A whole 404, because trial names hold digits too.
                    if re.search(r"\b404\b|not[_ ]found|sprite_deleted", str(error), re.I):
                        return True
            time.sleep(3 * attempt)
        return False

    def __enter__(self):
        self.sweep()
        # Every contender starts from the same ground, saved right before its trial.
        self.retry("POST", f"/sprites/{self.template}/checkpoint",
                   {"id": self.checkpoint, "comment": "clean ring"})
        # Set first: if the reply is lost, the fork may still exist and must be cleaned up.
        self.made = True
        try:
            self.retry("POST", f"/sprites/{self.template}/fork",
                       {"id": self.checkpoint, "new_sprite_name": self.name})
        except BaseException:
            # Python skips __exit__ when __enter__ fails, so clean up here or a stray Sprite keeps billing.
            self.__exit__()
            raise
        return self

    def retry(self, method, path, body):
        for attempt in range(1, 5):
            try:
                return events(self.send(method, path, body, timeout=120))
            except Exception as error:
                text = str(error).lower()
                # Both calls carry their own names, so "already exists" means an earlier try worked.
                if attempt > 1 and ("already" in text or "exists" in text):
                    return []
                if attempt == 4:
                    raise RingError(f"{path.rsplit('/', 1)[-1]} failed: {error}")
                time.sleep(3 * attempt)

    def shell(self, command, timeout=60, sprite=None):
        reply = events(self.send("POST", f"/sprites/{sprite or self.name}/exec",
                                 {"command": command, "timeout_ms": timeout * 1000, "stream": False,
                                  "max_output_bytes": 10_485_760}, timeout=timeout + 30))
        final = [e for e in reply if e.get("type") == "exec"]
        if not final:
            raise RingError("no result from the ring")
        return final[-1].get("exit_status"), final[-1].get("stdout") or ""

    def run(self, orders, limit=1500):
        out = "/tmp/arena-result"
        # Start it detached and check back with short calls. One long call could hit a gateway limit.
        # The checks also keep the fork awake, because a background process alone doesn't.
        self.shell(f"mkdir -p {out} && cd {RING_HOME} && setsid nohup python3 arena/ring_trial.py "
                   f"{shlex.quote(json.dumps(orders))} {out} >{out}/log.txt 2>&1 </dev/null & echo started")
        deadline = time.time() + limit
        misses = 0
        while time.time() < deadline:
            time.sleep(4)
            try:
                _, state = self.shell(f"cd {out}; if [ -f failed.txt ]; then echo FAILED; head -c 500 failed.txt; "
                                      "elif [ -f result.tar.gz ]; then echo READY; else echo WAIT; fi")
                misses = 0
            except Exception as error:
                misses += 1
                if misses >= 5:
                    raise RingError(f"lost contact with the ring: {error}")
                continue
            if state.startswith("FAILED"):
                raise RingError("ring failed: " + state[6:].strip())
            if state.startswith("READY"):
                _, data = self.shell(f"base64 -w0 {out}/result.tar.gz", timeout=120)
                return base64.b64decode(data, validate=True)
        raise RingError("trial ran past its time limit")

    def __exit__(self, *exc):
        if not self.made:
            return
        self.destroyed = self.destroy(self.name)
        if not self.destroyed:
            # A ring that may still be billing is a failed trial, never a quiet success.
            raise RingError(f"could not destroy the ring {self.name}; destroy it by hand")
        for attempt in range(2):  # The checkpoint is only needed while its fork exists.
            try:
                self.send("DELETE", f"/sprites/{self.template}/checkpoints/{self.checkpoint}")
                return
            except Exception:
                # Fly deletes checkpoints only on a running Sprite, and the template may have gone to sleep.
                try:
                    self.shell("true", sprite=self.template)
                except Exception:
                    return

    def record(self):
        return {"isolation": self.isolation, "sprite": self.name, "checkpoint": self.checkpoint,
                "destroyed": self.destroyed}


class LocalRing:
    isolation = "local folder copy (development only, no hardware isolation)"

    def __init__(self, trial_id):
        self.folder, self.destroyed = None, False

    def __enter__(self):
        self.folder = tempfile.mkdtemp(prefix="arena-ring-")
        for part in ("arena", "gauntlet"):
            shutil.copytree(os.path.join(ROOT, part), os.path.join(self.folder, part),
                            ignore=shutil.ignore_patterns("__pycache__"))
        return self

    def run(self, orders, limit=1500):
        out = os.path.join(self.folder, "out")
        done = subprocess.run([sys.executable, os.path.join(self.folder, "arena", "ring_trial.py"),
                               json.dumps(orders), out], capture_output=True, text=True, timeout=limit)
        if done.returncode:
            raise RingError("ring failed: " + (done.stderr.strip().splitlines() or ["no detail"])[-1][:300])
        with open(os.path.join(out, "result.tar.gz"), "rb") as handle:
            return handle.read()

    def __exit__(self, *exc):
        shutil.rmtree(self.folder, ignore_errors=True)  # The exact folder made in __enter__.
        self.destroyed = not os.path.exists(self.folder)

    def record(self):
        return {"isolation": self.isolation, "sprite": None, "checkpoint": None, "destroyed": self.destroyed}
