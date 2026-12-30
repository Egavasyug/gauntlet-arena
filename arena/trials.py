"""One trial, start to finish: ring, scores, memory, evidence, delivery."""
import datetime
import fcntl
import json
import os
import re
import secrets

from . import coach, evidence, meter, partners, rings

ROOT = rings.ROOT
GAUNTLET = os.path.join(ROOT, "gauntlet", "gauntlet.py")
# The public v1.2.0 release, as published in its SHA256SUMS.txt.
GAUNTLET_SHA256 = "7360012fd8b71859cd0d5a8ce22da221c5b9595229085f8886748d17a1a384ba"
RING_KEYS = ("model", "base_url", "connector", "path", "axes", "context_chars", "context_tokens", "min_tps",
             "min_quality", "min_depth", "declare_vram_mb", "timeout", "quality_max_tokens",
             "depth_max_tokens", "no_think", "full", "max_total_tokens", "trial_timeout",
             "serve")


def load_config(path=None):
    with open(path or os.environ.get("ARENA_CONFIG") or os.path.join(ROOT, "arena.json"), encoding="utf-8") as handle:
        config = json.load(handle)
    names = [c["name"] for c in config["contenders"]]
    if len(set(names)) != len(names) or not all(re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,59}", n) for n in names):
        raise ValueError("contender names must be unique: lowercase letters, digits, dots and dashes")
    for contender in config["contenders"]:
        windows = contender.get("windows") or []
        serve = contender.get("serve") or config.get("defaults", {}).get("serve") or []
        if windows != sorted(set(windows)) or (windows and not any("{window}" in part for part in serve)):
            raise ValueError("windows must go from small to large, and the serve command must use {window}")
    return config


def signature(report):
    """A failure in a few plain words, so the same kind of failure always reads the same."""
    parts = []
    for axis, label in (("quality_contract", "quality"), ("context_depth", "depth")):
        reasons = sorted({r["reason"] for r in (report.get(axis) or {}).get("results", []) if r["reason"] != "ok"})
        if reasons:
            parts.append(f"{label}: {', '.join(reasons)}")
    if "context_truncated" in report["glove_blockers"]:
        parts.append("depth: context truncated")
    if "speed" in report["glove_blockers"]:
        parts.append("speed: below the declared floor")
    return "; ".join(parts) or None


class Store:
    """The judge's records: one folder per trial, plus an append-only index."""

    def __init__(self, folder):
        self.folder = folder
        os.makedirs(os.path.join(folder, "bundles"), exist_ok=True)
        os.chmod(folder, 0o700)
        self.index = os.path.join(folder, "trials.jsonl")
        self.key, self.public_key = evidence.make_key(folder)

    def all(self):
        if not os.path.exists(self.index):
            return []
        with open(self.index, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def append(self, entry):
        with open(self.index, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def bundle_path(self, trial_id):
        return os.path.join(self.folder, "bundles", trial_id + ".zip")


def verdict_text(verdict, manifest_sha, box):
    """The GitHub comment. Built from scores and our own names only, never from model output."""
    show = lambda value: "not run" if value is None else value  # noqa: E731
    cost = "unknown" if verdict["cost"]["usd"] is None else f"${verdict['cost']['usd']:.4f}"
    seen = verdict["seen_before"]
    lines = [f"<!-- arena:{verdict['trial_id']} -->", f"## {verdict['verdict']}: {verdict['contender']}", "",
             "| Axis | Result |", "|---|---|",
             f"| Quality | {show(verdict['quality'])} |",
             f"| Depth, at {verdict['depth_context_chars'] or 0:,} characters | {show(verdict['depth'])} |",
             f"| Speed | {show(verdict['speed_tps'])} tokens a second |",
             f"| Cost | {cost} ({verdict['cost']['usd_basis']}) |",
             f"| Time | {verdict['cost']['seconds']} seconds |", ""]
    if verdict["failure"]:
        lines += [f"Why: {verdict['failure']}.",
                  f"Seen before: {len(seen)} time(s)." if seen else "Seen before: no.", ""]
    lines += [f"Coach: {verdict['coach']['why']}", ""]
    lines += [f"Trial `{verdict['trial_id']}`. Ring: {verdict['ring']['isolation']}.",
              f"Manifest SHA-256: `{manifest_sha}`",
              f"Evidence in Box: `{box['file']}`" if box.get("status") == "done" else "Evidence in Box: not saved"]
    return "\n".join(lines)


def run_match(config, store, contender_name, ring_for, trial_id=None, stage=lambda text: None, may_go_on=lambda: True):
    """A trial, then whatever rematches the coach orders. Returns every round's record."""
    rounds = [run_trial(config, store, contender_name, ring_for, trial_id, stage, may_go_on=may_go_on)]
    # Each rematch must use a bigger window, so a match always ends.
    while rounds[-1]["coach"]["move"] == "rematch":
        stage("Coach: " + rounds[-1]["coach"]["why"])
        rounds.append(run_trial(config, store, contender_name, ring_for, None, stage, rounds[-1], may_go_on))
    stage("Coach: " + rounds[-1]["coach"]["why"])
    return rounds


def run_trial(config, store, contender_name, ring_for, trial_id=None, stage=lambda text: None, last=None,
              may_go_on=lambda: True):
    contender = next((c for c in config["contenders"] if c["name"] == contender_name), None)
    if contender is None:
        raise ValueError("unknown contender")
    with open(GAUNTLET, "rb") as handle:
        if evidence.sha256(handle.read()) != GAUNTLET_SHA256:
            raise RuntimeError("gauntlet.py is not the public v1.2.0 release")
    # One trial at a time, even if a second process starts one: the evidence chain needs an order.
    with open(os.path.join(store.folder, "lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _run(config, store, contender, ring_for, trial_id or new_id(), stage, last, may_go_on)


def new_id():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%m%d-%H%M%S-") + secrets.token_hex(2)


def _run(config, store, contender, ring_for, trial_id, stage, last, may_go_on):
    at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    orders = {**config.get("defaults", {}), **contender}
    orders = {key: orders[key] for key in RING_KEYS if key in orders}
    windows = contender.get("windows") or []
    window = last["coach"]["window"] if last else windows[0] if windows else None
    if window:
        orders["serve"] = [part.replace("{window}", str(window)) for part in orders["serve"]]
    ring = ring_for(trial_id)
    stage("Saving a clean checkpoint and forking a ring")
    with ring:
        stage("Contender is in the ring")
        archive = ring.run(orders, orders.get("trial_timeout", 1500))
        stage("Tearing the ring down")
    files = evidence.unpack(archive)
    report = json.loads(files["report.json"])
    exchanges = [json.loads(line) for line in files["exchanges.jsonl"].decode().splitlines()]
    quality, depth, speed = (report.get(k) for k in ("quality_contract", "context_depth", "speed_envelope"))
    failure = signature(report)
    # The arena's own records answer "same failure before?"; Pinecone adds failures that are only similar.
    seen = [e["trial_id"] for e in store.all() if failure and e["failure"] == failure]
    memory = partners.attempt(partners.recall, failure) if failure else {"status": "nothing to look up"}
    outcome = ("NO TEST" if "could_not_test" in report["glove_blockers"]
               else "GLOVED" if report["gloved"] else "NOT GLOVED")
    known = coach.lesson(store.all(), failure, memory.get("similar") or []) if failure else None
    decision = coach.decide(outcome, failure, window, windows, known)
    # Checked before signing, so the record never claims a rematch that wasn't allowed to happen.
    if decision["move"] == "rematch" and not may_go_on():
        decision = {"move": "stop", "why": f"A {decision['window']:,}-token rematch is next, but today's trials are used up."}
    verdict = {
        "window": window, "round": last["round"] + 1 if last else 1, "rematch_of": last and last["trial_id"],
        "coach": decision,
        "cured": {"failure": last["failure"], "window": window} if last and outcome == "GLOVED" else None,
        "trial_id": trial_id, "at": at, "contender": contender["name"], "model": report["model"],
        "verdict": outcome,
        "blockers": report["glove_blockers"], "failure": failure, "seen_before": seen, "memory": memory,
        "quality": quality and quality["score"], "depth": depth and depth["score"],
        "depth_context_chars": depth and depth["context_chars"],
        "speed_tps": speed and speed["median_tps"], "declared": report["declared_envelope"],
        "cost": meter.totals(exchanges, contender.get("price_per_million")), "ring": ring.record(),
        "gauntlet": {"version": report["script_version"], "test_version": report["test_version"],
                     "sha256": GAUNTLET_SHA256}}
    stage("Signing the evidence")
    earlier = store.all()
    files["verdict.json"] = evidence.dump(verdict)
    bundle, manifest_sha = evidence.seal(files, trial_id, at, earlier[-1]["manifest_sha256"] if earlier else None,
                                         store.key, store.public_key)
    with open(store.bundle_path(trial_id), "wb") as handle:
        handle.write(bundle)
    stage("Filing the evidence")
    receipts = {"box": partners.attempt(partners.archive, f"trial-{trial_id}.zip", bundle)}
    if failure:
        receipts["pinecone"] = partners.attempt(partners.remember, trial_id, failure, {
            "contender": contender["name"], "verdict": verdict["verdict"], "failure": failure, "at": at})
    elif verdict["cured"]:
        # Filed under the failure it cured, so the next model with that problem finds the answer.
        receipts["pinecone"] = partners.attempt(partners.remember, trial_id, last["failure"], {
            "contender": contender["name"], "verdict": outcome, "failure": last["failure"],
            "cured_by_window": window, "at": at})
    github = config.get("github") or {}
    if github.get("repo") and github.get("issue"):
        receipts["github"] = partners.attempt(partners.comment, github["repo"], github["issue"],
                                              verdict_text(verdict, manifest_sha, receipts["box"]))
    else:
        receipts["github"] = {"status": "not connected", "detail": "no repo set"}
    entry = {**verdict, "manifest_sha256": manifest_sha, "bundle_sha256": evidence.sha256(bundle), "receipts": receipts}
    store.append(entry)
    return entry


def ring_factory(config):
    """Pick the ring: real forks when a template Sprite is named, a local folder otherwise."""
    ring = config.get("ring") or {}
    if not ring.get("template"):
        return rings.LocalRing
    send = (rings.flyctl_transport(ring["flyctl_org"], os.path.expanduser(ring.get("flyctl", "flyctl")))
            if ring.get("flyctl_org") else rings.grant_transport())
    return lambda trial_id: rings.SpriteRing(send, ring["template"], trial_id)
