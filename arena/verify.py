#!/usr/bin/env python3
"""Check an evidence bundle without trusting the arena.

    python3 arena/verify.py bundle.zip --key arena.pub

1. The signature on the manifest is good, and made by the key you name.
2. Every file matches its signed hash.
3. Replay: the unmodified gauntlet.py runs again, fed the recorded answers, and
   must reach the same quality and depth scores. Speed can't be replayed, so it
   is recomputed from the recorded token counts and seconds instead.

Needs Python 3.9 or later and ssh-keygen. Calls no model and no website.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GAUNTLET = os.path.join(ROOT, "gauntlet", "gauntlet.py")
NAMES = {"report.json", "exchanges.jsonl", "ring.json", "verdict.json", "manifest.json", "manifest.json.sig"}
FLAGS = ("no_think", "full")


def check_signature(manifest, signature, public_key):
    with tempfile.TemporaryDirectory() as folder:
        signers, sig = os.path.join(folder, "signers"), os.path.join(folder, "sig")
        with open(signers, "w", encoding="utf-8") as handle:
            handle.write("arena " + " ".join(public_key.split()[:2]) + "\n")
        with open(sig, "wb") as handle:
            handle.write(signature)
        done = subprocess.run(["ssh-keygen", "-Y", "verify", "-q", "-f", signers, "-I", "arena",
                               "-n", "gauntlet-arena", "-s", sig], input=manifest, capture_output=True)
        return done.returncode == 0


def replay(exchanges, report):
    """Run gauntlet.py against a tiny local server that repeats the recorded answers."""
    waiting = [dict(call) for call in exchanges]
    mismatches = []

    class Tape(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            call = waiting.pop(0) if waiting else None
            # The runner's prompts are fixed, so each question must match the recording exactly.
            if call is None or call["request"] != asked:
                mismatches.append(True)
                status, reply = 500, {"error": "question does not match the recording"}
            else:
                status, reply = call["status"], call["reply"]
            data = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = HTTPServer(("127.0.0.1", 0), Tape)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    options, declared = report["options"], report["declared_envelope"]
    command = [sys.executable, "-I", GAUNTLET, "--base-url", f"http://127.0.0.1:{server.server_port}/v1",
               "--model", report["model"], "--axes", ",".join(report["axes_run"]),
               "--quality-max-tokens", str(options["quality_max_tokens"]),
               "--depth-max-tokens", str(options["depth_max_tokens"]),
               "--min-quality", str(declared["min_quality"]), "--min-depth", str(declared["min_depth"])]
    depth = report.get("context_depth")
    if depth:
        command += ["--context-chars", str(depth["context_chars"])]
    command += ["--" + flag.replace("_", "-") for flag in FLAGS if options.get(flag)]
    env = {k: v for k, v in os.environ.items() if k not in ("GAUNTLET_API_KEY", "OPENAI_API_KEY")}
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=120, env=env)
        again = json.loads(done.stdout)
    finally:
        server.shutdown()
        server.server_close()
    return again, bool(mismatches or waiting)


def recorded_tps(exchanges, slack=0.0):
    """Speed from the recording: the last two calls are the speed probes. Slack adds seconds to each."""
    rates = []
    for call in exchanges[-2:]:
        reply = call["reply"] if type(call["reply"]) is dict else {}
        tokens = (reply.get("usage") or {}).get("completion_tokens")
        rates.append(tokens / (call["seconds"] + slack)
                     if call["status"] == 200 and tokens and call["seconds"] else 0.0)
    return sum(rates) / len(rates) if rates else 0.0


def verify(path, public_key=None, expected_manifest=None):
    """Return a list of (check, passed, detail)."""
    results = []

    def add(name, passed, detail=""):
        results.append((name, bool(passed), detail))
        return passed

    with zipfile.ZipFile(path) as bundle:
        names = bundle.namelist()
        if not add("bundle holds exactly the expected files", set(names) == NAMES and len(names) == len(NAMES)):
            return results
        if not add("bundle is a sane size", sum(i.file_size for i in bundle.infolist()) < 60_000_000):
            return results
        files = {name: bundle.read(name) for name in names}
    manifest = json.loads(files["manifest.json"])
    add("signature matches " + ("the key you gave" if public_key else "the key inside the bundle"),
        check_signature(files["manifest.json"], files["manifest.json.sig"], public_key or manifest["public_key"]),
        "" if public_key else "this only shows the bundle is intact, not who made it; pass --key")
    if expected_manifest:
        add("manifest hash matches the published one",
            hashlib.sha256(files["manifest.json"]).hexdigest() == expected_manifest)
    evidence = NAMES - {"manifest.json", "manifest.json.sig"}
    add("every file matches its signed hash", set(manifest["files"]) == evidence and all(
        hashlib.sha256(files[name]).hexdigest() == manifest["files"][name]["sha256"] for name in evidence))
    verdict, report = json.loads(files["verdict.json"]), json.loads(files["report.json"])
    with open(GAUNTLET, "rb") as handle:
        add("your gauntlet.py is the one the trial used",
            hashlib.sha256(handle.read()).hexdigest() == verdict["gauntlet"]["sha256"])
    add("verdict repeats the report", verdict["trial_id"] == manifest["trial_id"]
        and verdict["model"] == report["model"] and verdict["blockers"] == report["glove_blockers"]
        and (verdict["verdict"] == "GLOVED") == report["gloved"])
    exchanges = [json.loads(line) for line in files["exchanges.jsonl"].decode().splitlines()]
    again, differs = replay(exchanges, report)
    add("replay asked the same questions", not differs)
    for axis, label in (("quality_contract", "quality"), ("context_depth", "depth")):
        if report.get(axis):
            add(f"replay reaches the same {label} score", again.get(axis) and again[axis]["score"] == report[axis]["score"]
                and verdict[label] == report[axis]["score"], str(report[axis]["score"]))
    if report.get("speed_envelope"):
        claimed, seen = report["speed_envelope"]["median_tps"], recorded_tps(exchanges)
        # gauntlet.py's clock wraps the meter's, so its speed can only read a little slower, never faster.
        add("speed fits the recorded tokens and seconds",
            recorded_tps(exchanges, 0.1) - 0.1 <= claimed <= seen + 0.1 and verdict["speed_tps"] == claimed,
            f"{claimed} claimed, {seen:.1f} recomputed")
    return results


def main():
    parser = argparse.ArgumentParser(description="Check a Gauntlet Arena evidence bundle")
    parser.add_argument("bundle")
    parser.add_argument("--key", help="file with the arena's public key, from the repo rather than the bundle")
    parser.add_argument("--manifest", help="manifest SHA-256 from the GitHub verdict")
    args = parser.parse_args()
    key = None
    if args.key:
        with open(args.key, encoding="utf-8") as handle:
            key = handle.read()
    try:
        results = verify(args.bundle, key, args.manifest)
    except (KeyError, TypeError, ValueError, OSError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        results = [("bundle can be read", False, f"{type(error).__name__}: {error}")]
    for name, passed, detail in results:
        print(("PASS  " if passed else "FAIL  ") + name + (f"  ({detail})" if detail else ""))
    sys.exit(0 if all(passed for _, passed, _ in results) else 1)


if __name__ == "__main__":
    main()
