"""Runs inside a ring (a disposable fork). Holds no keys and signs nothing.

Reads its orders as JSON from the first argument, runs the unmodified
gauntlet.py through the meter, and leaves one archive for the judge to collect.
"""
import json
import os
import subprocess
import sys
import tarfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from arena.connectors import model_base_url  # noqa: E402
from arena.meter import Meter  # noqa: E402

RESULT_FILES = ("report.json", "exchanges.jsonl", "ring.json")


def gauntlet_args(orders):
    """Turn a contender's settings into gauntlet.py flags. Only known flags get through."""
    args = []
    for name in ("axes", "context_chars", "context_tokens", "min_tps", "min_quality", "min_depth",
                 "declare_vram_mb", "timeout", "quality_max_tokens", "depth_max_tokens"):
        if orders.get(name) is not None:
            args += ["--" + name.replace("_", "-"), str(orders[name])]
    for name in ("no_think", "full"):
        if orders.get(name):
            args.append("--" + name.replace("_", "-"))
    return args


def start_model(orders, out):
    """Some contenders bring their own weights and run inside the ring. Start one and wait for it."""
    with open(os.path.join(out, "model.log"), "wb") as log:
        process = subprocess.Popen(orders["serve"], stdout=log, stderr=log, stdin=subprocess.DEVNULL)
    for _ in range(90):
        try:
            urllib.request.urlopen(orders["base_url"].rstrip("/") + "/models", timeout=2).close()
            return process
        except OSError:
            if process.poll() is not None:
                break
            time.sleep(1)
    process.kill()
    raise RuntimeError("the contender's model did not start")


def run(orders, out):
    os.makedirs(out, exist_ok=True)
    log = os.path.join(out, "exchanges.jsonl")
    open(log, "w").close()
    # Keys could only get here by mistake. Drop them, so gauntlet.py can't pick one up.
    env = {k: v for k, v in os.environ.items() if k not in ("GAUNTLET_API_KEY", "OPENAI_API_KEY")}
    model = start_model(orders, out) if orders.get("serve") else None
    started = time.time()
    with Meter(model_base_url(orders), orders["model"], log,
               max_total_tokens=orders.get("max_total_tokens", 1_000_000),
               timeout=orders.get("timeout", 180)) as meter:
        done = subprocess.run(
            [sys.executable, "-I", os.path.join(ROOT, "gauntlet", "gauntlet.py"),
             "--base-url", meter.base_url, "--model", orders["model"],
             "--json-out", os.path.join(out, "report.json"), *gauntlet_args(orders)],
            capture_output=True, text=True, env=env, timeout=orders.get("trial_timeout", 1500))
    if model:
        model.terminate()
    with open(os.path.join(out, "ring.json"), "w", encoding="utf-8") as handle:
        json.dump({"exit_code": done.returncode, "wall_seconds": round(time.time() - started, 2),
                   "gauntlet_stderr": done.stderr[-2000:], "python": sys.version.split()[0]}, handle)
    # Write under a temporary name, then rename: the judge never sees half an archive.
    archive = os.path.join(out, "result.tar.gz")
    with tarfile.open(archive + ".part", "w:gz") as tar:
        for name in RESULT_FILES:
            path = os.path.join(out, name)
            if os.path.exists(path):
                tar.add(path, arcname=name)
    os.replace(archive + ".part", archive)


if __name__ == "__main__":
    folder = sys.argv[2]
    try:
        run(json.loads(sys.argv[1]), folder)
    except Exception as error:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "failed.txt"), "w", encoding="utf-8") as handle:
            handle.write(f"{type(error).__name__}: {error}"[:500])
        raise
