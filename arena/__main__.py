"""python3 -m arena serve | trial <contender> | token | doctor"""
import argparse
import hashlib
import json
import os
import secrets
import urllib.error

from . import connectors, partners, rings, server, trials


def doctor(config):
    """Say what is connected and what is missing. Makes nothing and spends nothing."""
    wanted = {"box": "evidence archive", "pinecone": "failure memory", "github": "public verdicts"}
    ring = config.get("ring") or {}
    if ring.get("grants"):
        needed = {"sprite." + action for action in rings.GRANTS}
        try:
            status, text = rings.fly_socket("GET", "/v1/discovery")
            held = {g["service_name"] for g in json.loads(text).get("service_grants") or []
                    if any(d["name"] == ring["template"] for d in g.get("destinations") or [])}
            missing = sorted(needed - held)
            print(f"PROBLEM  rings: missing {', '.join(missing)}" if missing else "OK       rings: copy, run and destroy")
        except Exception as error:
            print(f"PROBLEM  rings: {type(error).__name__}")
    for name, use in wanted.items():
        try:
            base = connectors.find(name)
        except connectors.NotConnected as error:
            print(f"MISSING  {name}: {use} ({error})")
            continue
        test = {"box": "/2.0/folders/0/items?limit=1", "pinecone": "/indexes",
                "github": "/repos/" + (config.get("github") or {}).get("repo", "")}[name]
        headers = {**partners.PINECONE, "Sprites-Api-Version": "2026-12-01"}
        try:
            connectors.call("GET", base + test, headers=headers)
            print(f"OK       {name}: {use}")
        except urllib.error.HTTPError as error:
            print(f"PROBLEM  {name}: {use} (HTTP {error.code})")
        except Exception as error:
            print(f"PROBLEM  {name}: {use} ({type(error).__name__})")


def main():
    parser = argparse.ArgumentParser(prog="arena", description="Gauntlet Arena")
    parser.add_argument("command", choices=["serve", "trial", "token", "doctor", "make-index"])
    parser.add_argument("contender", nargs="?")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    args = parser.parse_args()
    config = trials.load_config()
    if args.command == "doctor":
        return doctor(config)
    if args.command == "make-index":
        partners.make_index()
        return print("Pinecone index made")
    store = trials.Store(os.environ.get("ARENA_DATA") or os.path.join(trials.ROOT, "data"))
    token_file = os.path.join(store.folder, "trial-token.sha256")
    if args.command == "token":
        token = secrets.token_urlsafe(24)
        with open(token_file, "w", encoding="utf-8") as handle:
            handle.write(hashlib.sha256(token.encode()).hexdigest())
        return print("Trial token, shown once. Save it in a password manager, then restart the arena:\n" + token)
    if args.command == "trial":
        rounds = trials.run_match(config, store, args.contender, trials.ring_factory(config),
                                  stage=lambda text: print("- " + text, flush=True))
        return print(json.dumps(rounds[-1], indent=2))
    token_sha256 = None
    if os.path.exists(token_file):
        with open(token_file, encoding="utf-8") as handle:
            token_sha256 = handle.read().strip()
    arena = server.Arena(config, store, trials.ring_factory(config), token_sha256)
    print(f"Arena on http://127.0.0.1:{args.port}", flush=True)
    server.make_server(arena, args.port).serve_forever()


if __name__ == "__main__":
    main()
