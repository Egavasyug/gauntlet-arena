"""Tests for the arena. No network, no model, no Fly account: everything outside is a stand-in."""
import base64
import hashlib
import io
import json
import os
import shutil
import socket
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import setup as installer  # noqa: E402
from arena import coach, connectors, evidence, meter, partners, rings, server, trials, verify  # noqa: E402

GOOD = ['{"n": 7, "s": "ok"}', '{"items": ["alpha","beta"]}', '{"a": {"b": true}}', '{"answer": 42}']


class FakeModel:
    """An OpenAI-style endpoint. `forgetful` answers the long prompts wrongly."""

    def __init__(self, forgetful=False, broken=False, cost=None):
        self.seen = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                fake.seen.append((self.path, dict(self.headers)))
                prompt = json.loads(raw)["messages"][0]["content"]
                if broken:
                    status, reply = 500, {"error": "down"}
                else:
                    status, reply = 200, {"choices": [{"message": {"content": fake.answer(prompt, forgetful)},
                                                       "finish_reason": "stop"}],
                                          "usage": {"prompt_tokens": max(1, len(prompt) // 4), "completion_tokens": 20}}
                    if cost is not None:
                        reply["usage"]["cost"] = cost
                time.sleep(0.02)  # Keeps the two clocks close enough to compare speeds.
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/v1"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    @staticmethod
    def answer(prompt, forgetful):
        for key, answer in zip(('"n"', '"items"', '"a"', '"answer"'), GOOD):
            if prompt.startswith("Reply with JSON") and key in prompt:
                return answer
        for word in ("kestrel", "larkspur", "perihelion"):
            if word in prompt:
                return "no idea" if forgetful else word
        return "1\n2\n3"

    def close(self):
        self.http.shutdown()
        self.http.server_close()


class ArenaCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="arena-test-")
        self.addCleanup(shutil.rmtree, self.folder)
        self.store = trials.Store(os.path.join(self.folder, "data"))

    def model(self, **kind):
        fake = FakeModel(**kind)
        self.addCleanup(fake.close)
        return fake

    def config(self, fake, **extra):
        return {"defaults": {"context_chars": 4000}, "contenders": [
            {"name": "test-model", "model": "m", "base_url": fake.url, **extra}]}

    def trial(self, fake, **extra):
        return trials.run_trial(self.config(fake, **extra), self.store, "test-model", rings.LocalRing)


class Trial(ArenaCase):
    def test_good_model_is_gloved_and_verifies(self):
        entry = self.trial(self.model())
        self.assertEqual((entry["verdict"], entry["quality"], entry["depth"]), ("GLOVED", 1.0, 1.0))
        self.assertIsNone(entry["cost"]["usd"])  # No price given, so no invented zero.
        self.assertTrue(entry["ring"]["destroyed"])
        results = verify.verify(self.store.bundle_path(entry["trial_id"]), self.store.public_key, entry["manifest_sha256"])
        self.assertEqual([r for r in results if not r[1]], [])
        self.assertGreaterEqual(len(results), 10)

    def test_deliberate_failure_says_why_and_is_remembered(self):
        fake = self.model(forgetful=True)
        first, second = self.trial(fake), self.trial(fake)
        self.assertEqual((first["verdict"], first["failure"], first["seen_before"]),
                         ("NOT GLOVED", "depth: needle_miss", []))
        self.assertEqual(second["seen_before"], [first["trial_id"]])

    def test_dead_model_is_no_test_not_a_loss(self):
        self.assertEqual(self.trial(self.model(broken=True))["verdict"], "NO TEST")

    def test_verdicts_are_chained(self):
        fake = self.model()
        first, second = self.trial(fake), self.trial(fake)
        with zipfile.ZipFile(self.store.bundle_path(second["trial_id"])) as bundle:
            self.assertEqual(json.loads(bundle.read("manifest.json"))["previous_manifest_sha256"], first["manifest_sha256"])

    def test_provider_cost_wins_over_declared_price(self):
        entry = self.trial(self.model(cost=0.001), price_per_million={"in": 5, "out": 5})
        self.assertEqual(entry["cost"]["usd_basis"], "reported by the provider")
        self.assertAlmostEqual(entry["cost"]["usd"], 0.001 * entry["cost"]["calls"], places=6)

    def test_no_key_reaches_the_model_or_the_bundle(self):
        fake = self.model()
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-canary-123", "GAUNTLET_API_KEY": "sk-canary-456"}):
            entry = self.trial(fake)
        self.assertFalse(any("Authorization" in headers for _, headers in fake.seen))
        with zipfile.ZipFile(self.store.bundle_path(entry["trial_id"])) as bundle:
            self.assertFalse(any(b"canary" in bundle.read(name) for name in bundle.namelist()))

    def test_changed_gauntlet_is_refused(self):
        with mock.patch.object(trials, "GAUNTLET_SHA256", "0" * 64), self.assertRaises(RuntimeError):
            self.trial(self.model())


SMALL_MEMORY = """
import http.server, json, sys
window, stubborn = int(sys.argv[2]), sys.argv[3] == "yes"
sys.path.insert(0, sys.argv[4])
from tests.test_arena import FakeModel
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
    def do_POST(self):
        prompt = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"][0]["content"]
        size = len(prompt) // 4
        text = FakeModel.answer(prompt, size > window or stubborn)
        data = json.dumps({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                           "usage": {"prompt_tokens": min(size, window), "completion_tokens": 20}}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


class Coach(ArenaCase):
    """Models that really do lose text when their window is small."""

    def setup_models(self, **stubborn):
        contenders = []
        for name in ("first", "second"):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            contenders.append({"name": name, "model": "m", "base_url": f"http://127.0.0.1:{port}/v1", "windows": [1000, 2000, 4000],
                               "serve": [sys.executable, "-c", SMALL_MEMORY, str(port), "{window}",
                                         "yes" if stubborn.get(name) else "no", ROOT]})
        return {"defaults": {"context_chars": 12000}, "contenders": contenders}

    def match(self, config, name, **options):
        return trials.run_match(config, self.store, name, rings.LocalRing, **options)

    def test_climbs_until_cured_then_the_next_model_goes_straight_there(self):
        config = self.setup_models()
        first, second = self.match(config, "first"), self.match(config, "second")
        self.assertEqual([(r["window"], r["verdict"]) for r in first],
                         [(1000, "NOT GLOVED"), (2000, "NOT GLOVED"), (4000, "GLOVED")])
        self.assertEqual([r["window"] for r in second], [1000, 4000])  # It learned to skip 2,000.
        self.assertEqual(second[0]["coach"]["learned_from"]["trial_id"], first[-1]["trial_id"])
        self.assertEqual(second[1]["rematch_of"], second[0]["trial_id"])
        for entry in first + second:  # The coach's decisions are inside the signed evidence.
            checks = verify.verify(self.store.bundle_path(entry["trial_id"]), self.store.public_key)
            self.assertEqual([c for c in checks if not c[1]], [])
            with zipfile.ZipFile(self.store.bundle_path(entry["trial_id"])) as bundle:
                self.assertEqual(json.loads(bundle.read("verdict.json"))["coach"], entry["coach"])

    def test_stops_when_more_memory_would_not_help(self):
        rounds = self.match(self.setup_models(first=True), "first")
        self.assertEqual(rounds[-1]["coach"]["move"], "stop")
        self.assertIn("More memory won't help", rounds[-1]["coach"]["why"])
        self.assertIsNone(rounds[-1]["cured"])

    def test_the_daily_limit_stops_rematches(self):
        self.assertEqual(len(self.match(self.setup_models(), "first", may_go_on=lambda: False)), 1)

    def test_only_a_close_cure_from_pinecone_counts(self):
        cure = {"trial_id": "t1", "match": 91, "cured_by_window": 4000}
        self.assertEqual(coach.lesson([], "f", [cure])["window"], 4000)
        self.assertIsNone(coach.lesson([], "f", [{**cure, "match": 60}, {"trial_id": "t2", "match": 99}]))

    def test_the_real_daily_count_stops_a_rematch_started_from_the_page(self):
        config = self.setup_models()
        arena = server.Arena({**config, "daily_trials": 2}, self.store, rings.LocalRing, None)
        status, reply = arena.ask("first")
        self.assertEqual(status, 202)
        deadline = time.time() + 30
        while arena.jobs[reply["trial_id"]]["state"] != "done" and time.time() < deadline:
            time.sleep(0.05)
        entries = self.store.all()
        self.assertEqual([(e["window"], e["coach"]["move"]) for e in entries], [(1000, "rematch"), (2000, "stop")])
        with zipfile.ZipFile(self.store.bundle_path(entries[-1]["trial_id"])) as bundle:
            self.assertIn("used up", json.loads(bundle.read("verdict.json"))["coach"]["why"])
        self.assertEqual(arena.ask("second")[0], 429)

    def test_a_cure_survives_the_trip_through_pinecone(self):
        kept = []

        def pinecone(method, url, body=None, *args, **options):
            if url.endswith("/embed"):
                return {"data": [{"values": [1.0]}]}
            if url.endswith("/upsert"):
                return kept.extend(body["vectors"])
            return {"matches": [{**v, "score": 0.99} for v in kept[:body["topK"]]]}
        failure = "depth: context truncated"
        with mock.patch.object(partners.connectors, "find", return_value="http://x"), \
                mock.patch.object(partners.connectors, "call", side_effect=pinecone):
            for number in range(5):  # Five plain failures come back ahead of the cure.
                partners.remember(f"loss-{number}", failure, {"failure": failure})
            partners.remember("win", failure, {"failure": failure, "cured_by_window": 4000.0})
            known = coach.lesson([], failure, partners.recall(failure)["similar"])
        self.assertEqual((known["window"], known["trial_id"], known["from"]), (4000, "win", "Pinecone"))

    def test_a_waiting_trial_keeps_its_place_in_the_daily_count(self):
        arena = server.Arena({"contenders": [{"name": "a"}], "daily_trials": 2}, self.store, rings.LocalRing, None)
        arena.jobs = {"1": {"state": "running", "day": ""}}
        self.assertTrue(arena.room_today())
        arena.jobs["2"] = {"state": "queued", "day": ""}
        self.assertFalse(arena.room_today())

    def test_every_rematch_is_bigger_so_every_match_ends(self):
        windows = [1000, 2000, 4000]
        for verdict in ("GLOVED", "NOT GLOVED", "NO TEST"):
            for failure in (None, "depth: context truncated", "depth: needle_miss", "quality: x; depth: context truncated"):
                for window in (None, *windows):
                    for allowed in ([], windows):
                        for known in (None, *({"window": w, "trial_id": "t"} for w in (500, 1000, 4000, 9999))):
                            move = coach.decide(verdict, failure, window, allowed, known)
                            if move["move"] == "rematch":
                                self.assertIn(move["window"], allowed)
                                self.assertGreater(move["window"], window)

    def test_a_lesson_never_shrinks_or_repeats_the_window(self):
        for window in (1000, 2000):
            move = coach.decide("NOT GLOVED", "depth: context truncated", 2000, [1000, 2000, 4000], {"window": window, "trial_id": "t"})
            self.assertEqual(move["window"], 4000)
        self.assertEqual(coach.decide("NOT GLOVED", "depth: context truncated", 4000, [1000, 4000], None)["move"], "stop")

    def test_windows_need_a_serve_command_that_uses_them(self):
        path = os.path.join(self.folder, "bad.json")
        for contender in ({"name": "a", "windows": [1, 2]}, {"name": "a", "windows": [2, 1], "serve": ["{window}"]}):
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"contenders": [contender]}, handle)
            with self.assertRaises(ValueError):
                trials.load_config(path)

    def test_the_pick_is_the_fastest_that_passed(self):
        arena = server.Arena({"contenders": [{"name": n} for n in "abc"]}, self.store, rings.LocalRing, None)
        entry = lambda n, v, s: {"contender": n, "verdict": v, "speed_tps": s, "trial_id": "t"}  # noqa: E731
        self.assertEqual(arena.pick({"a": entry("a", "GLOVED", 30), "b": entry("b", "GLOVED", 40),
                                      "c": entry("c", "NOT GLOVED", 90)})["label"], "b")
        self.assertIsNone(arena.pick({"c": entry("c", "NOT GLOVED", 90)}))


class Tampering(ArenaCase):
    def edit(self, path, name, change):
        with zipfile.ZipFile(path) as bundle:
            files = {n: bundle.read(n) for n in bundle.namelist()}
        files[name] = change(files[name])
        with zipfile.ZipFile(path, "w") as bundle:
            for n, data in files.items():
                bundle.writestr(n, data)

    def failed(self, path, key=None):
        return [name for name, passed, _ in verify.verify(path, key) if not passed]

    def test_edited_verdict_fails(self):
        path = self.store.bundle_path(self.trial(self.model(forgetful=True))["trial_id"])
        self.edit(path, "verdict.json", lambda d: d.replace(b"NOT GLOVED", b"GLOVED"))
        self.assertIn("every file matches its signed hash", self.failed(path))

    def test_another_key_fails(self):
        path = self.store.bundle_path(self.trial(self.model())["trial_id"])
        other = trials.Store(os.path.join(self.folder, "other"))
        self.assertIn("signature matches the key you gave", self.failed(path, other.public_key))

    def test_signed_lie_is_caught_by_replay(self):
        # Even the arena itself can't sign a better score than the recorded answers support.
        entry = self.trial(self.model(forgetful=True))
        path = self.store.bundle_path(entry["trial_id"])
        with zipfile.ZipFile(path) as bundle:
            files = {n: bundle.read(n) for n in bundle.namelist() if not n.startswith("manifest")}
        report, verdict = json.loads(files["report.json"]), json.loads(files["verdict.json"])
        report["context_depth"]["score"] = verdict["depth"] = 1.0
        report["gloved"], report["glove_blockers"], verdict["verdict"], verdict["blockers"] = True, [], "GLOVED", []
        files["report.json"], files["verdict.json"] = evidence.dump(report), evidence.dump(verdict)
        bundle, _ = evidence.seal(files, entry["trial_id"], entry["at"], None, self.store.key, self.store.public_key)
        with open(path, "wb") as handle:
            handle.write(bundle)
        self.assertEqual(self.failed(path, self.store.public_key), ["replay reaches the same depth score"])


class RingArchive(unittest.TestCase):
    def pack(self, members):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:gz") as tar:
            for info, data in members:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return out.getvalue()

    def test_unexpected_or_linked_files_are_refused(self):
        link = tarfile.TarInfo("report.json")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        for info in (tarfile.TarInfo("../../escape"), tarfile.TarInfo("extra.txt"), link):
            with self.assertRaises(ValueError):
                evidence.unpack(self.pack([(info, b"")]))

    def test_missing_files_are_refused(self):
        with self.assertRaises(ValueError):
            evidence.unpack(self.pack([(tarfile.TarInfo("report.json"), b"{}")]))


class MeterGuard(ArenaCase):
    def post(self, url, body):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode()), timeout=5) as r:
                return r.status
        except urllib.error.HTTPError as error:
            return error.code

    def test_only_its_own_model_path_and_budget(self):
        log = os.path.join(self.folder, "log")
        ask = {"model": "m", "messages": [{"role": "user", "content": "hi"}]}
        with meter.Meter(self.model().url, "m", log, max_calls=1) as ring:
            self.assertEqual(self.post(ring.base_url + "/chat/completions", {**ask, "model": "other"}), 403)
            self.assertEqual(self.post(ring.base_url + "/files", ask), 404)
            self.assertEqual(self.post(ring.base_url + "/chat/completions", ask), 200)
            self.assertEqual(self.post(ring.base_url + "/chat/completions", ask), 429)


class GrantedRing(unittest.TestCase):
    """The judge's calls to Fly's control socket, against a stand-in."""

    def send(self, status=200, reply=None, seen=None):
        def call(method, path, body=None, timeout=60):
            if seen is not None:
                seen.append((method, path, body))
            return status, json.dumps(reply or {})
        return rings.grant_transport(call)

    def grant(self, *names, **extra):
        return {"service_grants": [{"service_name": "sprite.destroy",
                                    "destinations": [{"name": n} for n in names], **extra}]}

    def test_only_rings_are_listed(self):
        reply = json.loads(self.send(reply=self.grant("arena-ring", "arena-ring-1"))("GET", "/sprites?prefix=arena-ring-"))
        self.assertEqual(reply, {"sprites": [{"name": "arena-ring-1"}]})

    def test_a_partial_or_missing_list_is_an_error(self):
        for reply in ({}, self.grant("arena-ring", destinations_truncated=True)):
            with self.assertRaises(rings.RingError):
                self.send(reply=reply)("GET", "/sprites?prefix=arena-ring-")

    def test_calls_match_what_fly_expects(self):
        seen = []
        send = self.send(seen=seen)
        send("POST", "/sprites/r/fork", {"id": "c", "new_sprite_name": "r-1"})
        send("POST", "/sprites/r/exec", {"command": "echo hi", "stream": False, "timeout_ms": 5})
        send("DELETE", "/sprites/r-1")
        send("DELETE", "/sprites/r/checkpoints/c")
        self.assertEqual(seen, [
            ("POST", "/v1/sprites/r/control/fork", {"id": "c", "new_sprite_name": "r-1"}),
            ("POST", "/v1/sprites/r/control/exec", {"timeout_ms": 5, "argv": ["sh", "-c", "echo hi"]}),
            ("POST", "/v1/sprites/r-1/control/destroy", None),
            ("POST", "/v1/sprites/r/control/exec", {"argv": ["sprite-env", "checkpoint", "delete", "c"]})])

    def test_only_not_found_proves_a_ring_is_gone(self):
        ring = rings.SpriteRing(self.send(404, {"error": {"code": "not_found"}}), "arena-ring", "x")
        self.assertTrue(ring.destroy("arena-ring-x"))
        ring = rings.SpriteRing(self.send(409, {"error": {"code": "sprite_deleted"}}), "arena-ring", "x")
        self.assertTrue(ring.destroy("arena-ring-x"))
        # Refused calls prove nothing, even when the ring's own name contains 404.
        with unittest.mock.patch.object(rings.time, "sleep"):
            refused = rings.SpriteRing(self.send(403, {"error": {"code": "forbidden"}}), "arena-ring", "x")
            self.assertFalse(refused.destroy("arena-ring-1228-140404-404a"))


class Installer(unittest.TestCase):
    """setup.py against a stand-in for flyctl. Nothing here reaches Fly."""

    def grants(self, existing):
        fly = mock.Mock(org="test-org")
        fly.api.side_effect = lambda method, path, body=None: {"data": existing} if method == "GET" else None
        with mock.patch("builtins.print"):
            installer.ring_grants(fly)
        return [c.args[2] for c in fly.api.call_args_list if c.args[0] == "POST"]

    def test_grants_are_made_once(self):
        made = self.grants([])
        self.assertEqual([g["service_name"] for g in made],
                         ["sprite.checkpoint", "sprite.fork", "sprite.exec", "sprite.destroy"])
        self.assertEqual(self.grants(made), [])

    def test_a_grant_with_our_name_but_a_wider_reach_stops_setup(self):
        for change in ({"target": {"allow_all": True}}, {"source": {"labels_all": ["other"]}},
                       {"target": {"labels_all": ["arena-ring"], "allow_all": True}}, {"service_name": "sprite.exec"}):
            made = self.grants([])
            made[0] = {**made[0], **change}
            with self.assertRaises(SystemExit) as stopped:
                self.grants(made)
            self.assertIn("allows something else", str(stopped.exception))

    def finish(self, log, connected=True):
        """Run the whole installer with every trial leaving this log behind."""
        fly = mock.Mock(org="test-org")
        fly.shell.return_value = mock.Mock(stdout=log)
        fly.run.return_value = '{"url": "https://arena.test"}'
        skip = {name: mock.DEFAULT for name in ("make_sprite", "ready_ring", "ring_grants", "push_code", "pick_org")}
        with mock.patch.multiple(installer, Fly=mock.Mock(return_value=fly), **skip), \
                mock.patch.object(installer.os.path, "exists", return_value=True), \
                mock.patch.object(installer.time, "sleep"), mock.patch("builtins.print") as said, \
                mock.patch("builtins.input", return_value="yes"), mock.patch.object(installer, "partner", return_value=connected), \
                mock.patch.object(sys, "argv", ["setup.py"]):
            installer.main()
        self.said = " ".join(str(c.args[0]) for c in said.call_args_list if c.args)
        return [c.args[1] for c in fly.shell.call_args_list if "arena trial" in c.args[1] and "nohup" in c.args[1]]

    def test_setup_says_when_the_entry_would_not_qualify(self):
        self.finish('  "verdict": "GLOVED",', connected=False)
        self.assertIn("NOT READY TO ENTER", self.said)
        self.finish('  "verdict": "GLOVED",')
        self.assertNotIn("NOT READY", self.said)

    def test_an_unfinished_trial_fails_the_install(self):
        starts = self.finish('  "verdict": "NOT GLOVED",')  # A model may lose; the install still worked.
        self.assertTrue(starts)
        for command in starts:  # An old log must be gone before the new trial starts.
            self.assertLess(command.index("rm -f /tmp/"), command.index("nohup"))
        with self.assertRaises(SystemExit) as stopped:
            self.finish("")
        self.assertIn("trials did not finish", str(stopped.exception))


class ForkedRing(ArenaCase):
    """SpriteRing against a stand-in for Fly's API."""

    def ring(self, **trouble):
        calls = []

        def send(method, path, body=None, timeout=60):
            calls.append((method, path, body))
            if method == "GET" and path.startswith("/sprites?"):
                return json.dumps({"sprites": [{"name": n} for n in trouble.get("existing", [])]})
            if method == "DELETE" and path in trouble.get("stuck", []):
                return json.dumps({"type": "error", "error": {"message": "try later"}})  # Sent with HTTP 200.
            if method == "GET":  # "Is it gone?"
                if path in trouble.get("stuck", []):
                    return json.dumps({"name": path})
                raise OSError("HTTP Error 404: Not Found")
            if method == "POST" and path.endswith("/fork") and trouble.get("fork_fails"):
                return json.dumps({"type": "error", "error": {"message": "no capacity"}})
            if path.endswith("/exec"):
                command = body["command"]
                out = "READY" if "result.tar.gz ]" in command else base64.b64encode(b"archive").decode() if "base64" in command else ""
                if trouble.get("trial_fails") and "result.tar.gz ]" in command:
                    out = "FAILED\nNotConnected: restricted"
                return json.dumps({"type": "exec", "exit_status": 0, "stdout": out})
            return "{}"
        return rings.SpriteRing(send, "arena-ring", "t1"), calls

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(rings.time, "sleep")
        patch.start()
        self.addCleanup(patch.stop)

    def test_checkpoint_then_fork_then_destroy(self):
        ring, calls = self.ring()
        with ring:
            self.assertEqual(ring.run({"model": "it's"}), b"archive")
        steps = [(m, p) for m, p, _ in calls if not p.endswith("/exec") and m != "GET"]
        self.assertEqual(steps, [("POST", "/sprites/arena-ring/checkpoint"), ("POST", "/sprites/arena-ring/fork"),
                                 ("DELETE", "/sprites/arena-ring-t1"), ("DELETE", "/sprites/arena-ring/checkpoints/t-t1")])
        self.assertTrue(ring.destroyed)

    def test_ring_is_destroyed_after_a_failure(self):
        for trouble in ({"fork_fails": True}, {"trial_fails": True}):
            ring, calls = self.ring(**trouble)
            with self.assertRaises(rings.RingError):
                with ring:
                    ring.run({})
            self.assertIn(("DELETE", "/sprites/arena-ring-t1", None), calls)

    def test_strays_are_destroyed_and_nothing_else(self):
        stray = "arena-ring-1228-195119-504b"
        ring, calls = self.ring(existing=["arena-ring", stray, "arena-ring-keep-me", "other"])
        with ring:
            pass
        gone = [p for m, p, _ in calls if m == "DELETE" and "checkpoints" not in p]
        self.assertEqual(gone, ["/sprites/" + stray, "/sprites/arena-ring-t1"])

    def test_a_ring_that_will_not_die_fails_the_trial(self):
        ring, _ = self.ring(stuck=["/sprites/arena-ring-t1"])
        with self.assertRaises(rings.RingError):
            with ring:
                pass
        stray = "arena-ring-1228-195119-504b"
        ring, calls = self.ring(existing=[stray], stuck=["/sprites/" + stray])
        with self.assertRaises(rings.RingError):
            ring.__enter__()
        self.assertFalse([c for c in calls if c[1].endswith("/fork")])


class Partners(unittest.TestCase):
    def test_box_refuses_an_account_with_other_files(self):
        root = {"total_count": 1, "entries": [{"type": "file", "name": "taxes.pdf", "id": "9"}]}
        with mock.patch.object(connectors, "find", return_value="http://gw"), \
                mock.patch.object(connectors, "call", return_value=root) as call:
            self.assertEqual(partners.attempt(partners.archive, "a.zip", b"x")["status"], "not connected")
            self.assertEqual(call.call_count, 1)

    def test_box_upload_uses_the_gateway_path(self):
        root = {"total_count": 1, "entries": [{"type": "folder", "name": partners.FOLDER, "id": "7"}]}
        saved = {"entries": [{"id": "55", "sha1": "abc"}]}
        with mock.patch.object(connectors, "find", return_value="http://gw"), \
                mock.patch.object(connectors, "call", side_effect=[root, saved]) as call:
            self.assertEqual(partners.attempt(partners.archive, "a.zip", b"PK")["file_id"], "55")
            self.assertEqual(call.call_args.args[1], "http://gw/upload/files/content")

    def test_partner_failure_never_raises(self):
        with mock.patch.object(connectors, "find", side_effect=connectors.NotConnected("restricted")):
            self.assertEqual(partners.attempt(partners.recall, "x"), {"status": "not connected", "detail": "restricted"})


class Web(ArenaCase):
    def setUp(self):
        super().setUp()
        self.fake = self.model()
        self.arena = server.Arena({**self.config(self.fake), "daily_trials": 2}, self.store, rings.LocalRing,
                                  hashlib.sha256(b"letmein").hexdigest())
        self.http = server.make_server(self.arena, 0)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.http.shutdown(), self.http.server_close()))

    def ask(self, path, body=None, token=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.http.server_port}{path}",
                                         None if body is None else json.dumps(body).encode(),
                                         {"X-Arena-Token": token} if token else {})
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                return reply.status, reply.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def test_trial_needs_the_token_and_a_known_contender(self):
        self.assertEqual(self.ask("/trial", {"model": "test-model"})[0], 401)
        self.assertEqual(self.ask("/trial", {"model": "test-model"}, "wrong")[0], 401)
        self.assertEqual(self.ask("/trial", {"model": "../../etc"}, "letmein")[0], 400)
        self.assertEqual(self.ask("/trial", ["x"], "letmein")[0], 400)

    def test_no_token_set_means_no_trials(self):
        self.arena.token_sha256 = None
        self.assertEqual(self.ask("/trial", {"model": "test-model"}, "")[0], 401)

    def test_trial_runs_and_can_be_watched_and_downloaded(self):
        status, body = self.ask("/trial", {"model": "test-model"}, "letmein")
        self.assertEqual(status, 202)
        trial = json.loads(body)
        for _ in range(100):
            state = json.loads(self.ask(trial["watch"])[1])
            if state["state"] == "done":
                break
            time.sleep(0.1)
        self.assertEqual(state["verdict"], "GLOVED")
        status, data = self.ask(f"/evidence/{trial['trial_id']}.zip")
        path = os.path.join(self.folder, "got.zip")
        with open(path, "wb") as handle:
            handle.write(data)
        self.assertEqual([r for r in verify.verify(path, self.store.public_key) if not r[1]], [])
        board = json.loads(self.ask("/api/board")[1])
        self.assertEqual(board["contenders"][0]["latest"]["trial_id"], trial["trial_id"])

    def test_daily_cap(self):
        codes = [self.ask("/trial", {"model": "test-model"}, "letmein")[0] for _ in range(3)]
        self.assertEqual(codes, [202, 202, 429])

    def test_private_files_are_unreachable(self):
        for path in ("/data/signing_key", "/evidence/../signing_key", "/evidence/..%2fsigning_key.zip", "/arena.json", "/signing_key"):
            self.assertEqual(self.ask(path)[0], 404, path)


class VerdictText(unittest.TestCase):
    def test_comment_has_the_hash_and_reads_unknown_cost(self):
        verdict = {"trial_id": "1", "contender": "c", "verdict": "NOT GLOVED", "quality": 1.0, "depth": 0.0,
                   "depth_context_chars": 24000, "speed_tps": 9, "failure": "depth: needle_miss", "seen_before": [],
                   "cost": {"usd": None, "usd_basis": "unknown: no price given", "seconds": 3},
                   "coach": {"move": "stop", "why": "It still missed facts."},
                   "ring": {"isolation": "forked Sprite"}}
        text = trials.verdict_text(verdict, "abc123", {"status": "failed"})
        for part in ("abc123", "unknown", "Seen before: no", "not saved", "It still missed facts."):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
