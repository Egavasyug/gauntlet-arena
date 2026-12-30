"""Finds Fly connectors. The arena never sees a key: the gateway adds it to each call."""
import json
import subprocess
import urllib.request


class NotConnected(Exception):
    pass


def find(provider, attempts=3):
    """Return the gateway address for a provider, or raise NotConnected."""
    problem = "lookup failed"
    for _ in range(attempts):  # The first lookup after a wake-up can hang.
        try:
            done = subprocess.run(["sprite-env", "connectors", "find", provider],
                                  capture_output=True, text=True, timeout=10)
            data = json.loads(done.stdout)
        except FileNotFoundError:
            raise NotConnected("not running on a Sprite")
        except (subprocess.TimeoutExpired, ValueError):
            continue
        url = (data.get("connector") or {}).get("gateway_base_url")
        if data.get("match") == "connected" and url:
            return url.rstrip("/")
        raise NotConnected(str(data.get("match") or "none"))
    raise NotConnected(problem)


def call(method, url, body=None, headers=None, timeout=15, raw=None):
    """One HTTP call. Returns parsed JSON, or None for an empty reply."""
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    sent = {"Content-Type": "application/json", "User-Agent": "gauntlet-arena", **(headers or {})}
    request = urllib.request.Request(url, data=data, method=method, headers=sent)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        text = response.read().decode("utf-8", "replace")
    return json.loads(text) if text.strip() else None


def model_base_url(orders):
    """Where the contender lives: a direct address, or a connector plus its API path."""
    if orders.get("base_url"):
        return orders["base_url"]
    return find(orders["connector"]) + orders.get("path", "/v1")
