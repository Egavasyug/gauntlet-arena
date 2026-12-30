#!/usr/bin/env python3
"""Builds the whole Gauntlet Arena in your own Fly organization.

You need: Python 3, flyctl signed in (`fly auth login`), a new empty Box account
and a free Pinecone account. Run `python3 setup.py`. It is safe to run again: it
checks what exists and carries on from there. It never asks for a key. You type
keys only into Fly's own connector page.
"""
import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
JUDGE, RING = "arena-judge", "arena-ring"
GRANTS = ("checkpoint", "fork", "exec", "destroy")  # What the judge may do to rings.
# Ollama runs the contenders inside the ring. Pinned, and checked before it is unpacked.
OLLAMA_URL = "https://github.com/ollama/ollama/releases/download/v0.40.26/ollama-linux-amd64.tar.zst"
OLLAMA_SHA256 = "af4d3fd9162092b20626fcf1c28903d45fffe4b32a58a10343121467122a802d"


def say(text):
    print("\n==> " + text, flush=True)


def stop(text):
    sys.exit("\nSTOPPED: " + text + "\nFix that, then run setup.py again. It carries on from here.")


class Fly:
    def __init__(self, binary, org):
        self.binary, self.org = binary, org

    def run(self, *args, stdin=None, timeout=300, check=True):
        done = subprocess.run([self.binary, *args], input=stdin, capture_output=True, text=True, timeout=timeout)
        if check and done.returncode:
            # Name only the command, never its input: that can hold the ring key.
            stop(f"`fly {' '.join(args[:3])}` failed: {(done.stderr or done.stdout).strip()[-400:]}")
        return done.stdout if check else done

    def sprites(self, *args, **options):
        """For example sprites("list"). The organization is always named."""
        return self.run("sprites", *args[:1], "-o", self.org, *args[1:], **options)

    def api(self, method, path, body=None):
        args = ["sprites", "api", "-o", self.org, "/v1" + path, "-X", method,
                "-H", "Sprites-Api-Version: 2026-12-01", "-H", "Content-Type: application/json"]
        text = self.run(*args, *([] if body is None else ["--data-binary", "@-"]),
                        stdin=None if body is None else json.dumps(body))
        return json.loads(text) if text.strip() else None

    def shell(self, sprite, script, minutes=2, check=True):
        return self.run("sprites", "exec", "-o", self.org, "-s", sprite, "--timeout", f"{minutes}m", "--",
                        "sh", "-c", script, timeout=minutes * 60 + 60, check=check)


def pick_org(binary, wanted):
    done = subprocess.run([binary, "orgs", "list", "--json"], capture_output=True, text=True, timeout=60)
    if done.returncode:
        stop("flyctl is not signed in. Run: fly auth login")
    orgs = json.loads(done.stdout)
    if wanted:
        return wanted if wanted in orgs else stop(f"no organization called {wanted}. You have: {', '.join(orgs)}")
    if len(orgs) == 1:
        return next(iter(orgs))
    print("Your Fly organizations:", ", ".join(orgs))
    answer = input("Which one gets the arena? ").strip()
    return answer if answer in orgs else stop("that is not one of them")


def push_code(fly, sprite, parts):
    """Copy only the named parts, so nothing from this folder's data/ can travel along."""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for source, target in parts:
            tar.add(os.path.join(HERE, source), target,
                    filter=lambda item: None if "__pycache__" in item.name else item)
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "code.tgz")
        with open(path, "wb") as handle:
            handle.write(packed.getvalue())
        fly.run("sprites", "file", "push", "-o", fly.org, "-s", sprite, path, "/home/sprite/code.tgz")
    home = "/home/sprite/arena-ring" if sprite == RING else "/home/sprite/arena"
    fly.shell(sprite, f"mkdir -p {home} && tar -C {home} -xzf /home/sprite/code.tgz && rm -f /home/sprite/code.tgz")
    return home


def make_sprite(fly, name, limit):
    existing = {s["name"] for s in json.loads(fly.sprites("list", "--json"))["sprites"]}
    if name not in existing:
        fly.sprites("create", name, "--skip-console")
    fly.run("sprites", "spend-limit", "set", "-o", fly.org, name, str(limit))
    print(f"    {name}: ready, stops at ${limit} a month")


def ready_ring(fly, models):
    """Put the contenders in the ring, then cut it off from the internet for good."""
    push_code(fly, RING, [("arena", "arena"), ("gauntlet", "gauntlet")])
    # Reopen first, in case this is a second run and a model is missing.
    fly.api("DELETE", f"/sprites/{RING}/policy/network")
    pulls = " && ".join(f"(bin/ollama list | grep -q '^{m} ' || bin/ollama pull {m} >/dev/null 2>&1)" for m in models)
    # Setup runs detached and is checked in short calls, so a dropped connection can't kill it.
    # The GPU libraries are skipped: Sprites have no GPU, and they are most of the download's size.
    script = f"""set -e
mkdir -p ~/contender; cd ~/contender
if [ ! -x bin/ollama ]; then
  curl -fsSL --retry 3 -o /tmp/ollama.tar.zst {OLLAMA_URL}
  echo '{OLLAMA_SHA256}  /tmp/ollama.tar.zst' | sha256sum -c -
  command -v zstd >/dev/null || (sudo apt-get update -qq && sudo apt-get install -y -qq zstd)
  tar --zstd -xf /tmp/ollama.tar.zst --exclude='*cuda*' --exclude='*rocm*' --exclude='*vulkan*' --exclude='*mlx*'
  rm /tmp/ollama.tar.zst
fi
export OLLAMA_MODELS=$PWD/models OLLAMA_HOST=127.0.0.1:11434
bin/ollama serve >/tmp/ollama.log 2>&1 & server=$!
trap 'kill $server' EXIT
sleep 4
{pulls}
bin/ollama list
"""
    fly.shell(RING, f"cat > /tmp/ready.sh <<'READY'\n{script}\nREADY\nrm -f /tmp/ready.done; sprite-env keep-awake --for 30m; "
                    "(setsid sh -c 'bash /tmp/ready.sh; echo exit $? > /tmp/ready.done' >/tmp/ready.log 2>&1 </dev/null &)")
    deadline = time.time() + 1500
    while time.time() < deadline:
        time.sleep(10)
        state = fly.shell(RING, "cat /tmp/ready.done 2>/dev/null || echo busy; tail -c 400 /tmp/ready.log", check=False)
        if state.stdout.startswith("exit 0"):
            break
        if state.stdout.startswith("exit"):
            stop("the ring could not be prepared: " + state.stdout[-400:])
        print("    still downloading the contenders...", flush=True)
    else:
        stop("the contenders took over 25 minutes to download")
    fly.shell(RING, "sprite-env keep-awake --release; rm -f /tmp/ready.sh /tmp/ready.done")
    fly.api("POST", f"/sprites/{RING}/policy/network", {"rules": [{"domain": "*", "action": "deny"}]})
    blocked = fly.shell(RING, "curl -s -m 8 -o /dev/null https://example.com && echo OPEN || echo CLOSED").strip()
    if blocked != "CLOSED":
        stop("the ring can still reach the internet")
    print("    contenders are in; the ring has no internet")


def connections(fly):
    return fly.api("GET", "/oauth/connections")["connections"]


def ring_grants(fly):
    """Let the judge control rings, and nothing else. Copies inherit the ring's label, so the grants cover them."""
    for name in (JUDGE, RING):
        fly.run("sprites", "labels", "add", "-o", fly.org, name, name)
    existing = {g["id"]: g for g in fly.api("GET", "/service-grants")["data"]}
    for action in GRANTS:
        wanted = {"id": f"arena-{action}", "service_name": f"sprite.{action}",
                  "source": {"labels_all": [JUDGE]}, "target": {"labels_all": [RING]}}
        found = existing.get(wanted["id"])
        if not found:
            fly.api("POST", "/service-grants", {**wanted, "description": f"Arena judge may {action} arena rings"})
        elif {key: found.get(key) for key in wanted} != wanted:
            # A grant with our name but a different reach could cover other Sprites. Never trust the name alone.
            stop(f"a grant called {wanted['id']} exists but allows something else. Delete it: "
                 f"fly sprites grants delete {wanted['id']} -o {fly.org}")
    print("    the judge may copy, run and destroy rings; no key was made")


def partner(fly, provider, instructions):
    """Wait for the person to connect a partner on Fly's page, then let only the judge use it."""
    opened = False
    while True:
        found = next((c for c in connections(fly) if c["provider"] == provider), None)
        if found:
            break
        page = f"https://fly.io/dashboard/{fly.org}/sprites/connectors/new?type={provider}&sprite={JUDGE}"
        print(f"\n    {provider.upper()}: {instructions}\n    {page}")
        if not opened:
            webbrowser.open(page)
            opened = True
        if input("    Press Enter when it's connected, or type skip: ").strip().lower() == "skip":
            return False
    policy = found.get("access_policy") or {}
    if policy.get("name_prefix") == JUDGE:
        print(f"    {provider}: connected, judge only")
    elif any(policy.get(k) for k in ("name_prefix", "sprite_labels", "allow_all")):
        # Something else already uses this connector, so its access is not ours to change.
        print(f"    {provider}: already used by other Sprites, left alone. The arena will run without it.")
        return False
    else:
        fly.api("PUT", f"/oauth/connections/{found['id']}", {"access_policy": {"name_prefix": JUDGE}})
        print(f"    {provider}: connected, judge only")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--org", help="Fly organization slug")
    parser.add_argument("--limit", type=float, default=2.0, help="monthly stop for each of the two Sprites, in dollars")
    parser.add_argument("--skip-partners", action="store_true", help="don't ask for Box and Pinecone")
    parser.add_argument("--private", action="store_true", help="keep the page visible to your organization only")
    args = parser.parse_args()
    binary = shutil.which("fly") or shutil.which("flyctl") or os.path.expanduser("~/.fly/bin/flyctl")
    if not os.path.exists(binary):
        stop("flyctl is missing. Get it at https://fly.io/docs/flyctl/install/")
    fly = Fly(binary, pick_org(binary, args.org))
    with open(os.path.join(HERE, "arena.fly.json"), encoding="utf-8") as handle:
        config = json.load(handle)
    print(f"""
This builds the arena in the Fly organization "{fly.org}":
  - two Sprites, {JUDGE} and {RING}, each set to stop at ${args.limit:g} a month
  - permission for {JUDGE} to copy, run and destroy Sprites labeled {RING}, and nothing else
  - Box and Pinecone connectors that only the judge can use
  - {'a page only your organization can open' if args.private else 'a public web page'}
Each trial also makes one short-lived copy of {RING}, destroyed right after.""")
    if input("Type yes to build it: ").strip().lower() != "yes":
        sys.exit("Nothing was made.")

    say("1 of 5: two Sprites")
    make_sprite(fly, JUDGE, args.limit)
    make_sprite(fly, RING, args.limit)
    say("2 of 5: contenders (a few minutes)")
    ready_ring(fly, sorted({c["model"] for c in config["contenders"]}))
    say("3 of 5: permissions and connectors")
    ring_grants(fly)
    box = pinecone = False
    if not args.skip_partners:
        box = partner(fly, "box", "sign in with the NEW EMPTY Box account and approve.")
        pinecone = partner(fly, "pinecone", "paste your Pinecone key into Fly's page.")
    say("4 of 5: the judge")
    home = push_code(fly, JUDGE, [("arena", "arena"), ("gauntlet", "gauntlet"), ("web", "web"),
                                  ("arena.fly.json", "arena.json")])
    if pinecone:
        fly.shell(JUDGE, f"cd {home} && python3 -m arena make-index || true")
    print(fly.shell(JUDGE, f"cd {home} && python3 -m arena doctor"))
    # Always register again: replacing the service also restarts it on the new code.
    fly.run("sprites", "services", "register", "-o", fly.org, "-s", JUDGE, "http", "--port", "8080", "--cwd", home,
            "--", "python3", "-m", "arena", "serve", "--port", "8080")
    fly.run("sprites", "config", "update", "-o", fly.org, "-s", JUDGE, "--url-auth",
            "sprite" if args.private else "public")
    say("5 of 5: first matches (up to 10 minutes each)")
    unfinished = 0
    for contender in config["contenders"]:
        # Clear the old log first, so an earlier run's verdict can't stand in for this one.
        fly.shell(JUDGE, f"cd {home}; rm -f /tmp/{contender['name']}.log; (setsid nohup python3 -m arena trial {contender['name']} "
                         f">/tmp/{contender['name']}.log 2>&1 </dev/null &)")
        deadline = time.time() + 2400
        while time.time() < deadline:
            time.sleep(10)
            log = fly.shell(JUDGE, f"pgrep -f 'arena trial {contender['name']}$' >/dev/null && echo busy; "
                                   f"grep '^- Coach' /tmp/{contender['name']}.log; "
                                   f"grep -m1 '\"verdict\"' /tmp/{contender['name']}.log", check=False).stdout
            if not log.startswith("busy"):
                break
        for line in log.splitlines():
            if line.startswith("- Coach"):
                print("      " + line[2:])
        print(f"    {contender['label']}: {log.split(':')[-1].strip(' ,') if 'verdict' in log else 'did not finish; see /tmp on ' + JUDGE}")
        unfinished += 'verdict' not in log
    url = json.loads(fly.run("sprites", "url", "-o", fly.org, "-s", JUDGE, "--json"))["url"]
    if unfinished:
        stop(f"{unfinished} of {len(config['contenders'])} trials did not finish, so the arena is not ready. The page is at {url}")
    if not box and not pinecone:
        # Hack-mas requires a connector, and the ring grants are not one.
        say("Built, but NOT READY TO ENTER. Hack-mas requires at least one connector. Your arena: " + url)
        return print("Run setup.py again and connect Box or Pinecone.")
    say("Done. Your arena: " + url)
    print("Next: read SAVAGE.md, step 4.")


if __name__ == "__main__":
    main()
