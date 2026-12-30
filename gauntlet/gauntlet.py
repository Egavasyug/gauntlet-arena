#!/usr/bin/env python3
# Copyright (c) 2026 Peregrines AI, Inc.
# Licensed under the MIT License.
"""OGACS 3D Gauntlet - public black-box runner (stdlib only, no keys required).

Runs three axes against any OpenAI-compatible /chat/completions endpoint:
  1. quality_contract  - exact JSON contract compliance probes
  2. context_depth     - needle recall inside long synthetic context
  3. speed_envelope    - generated tokens/sec vs YOUR declared envelope
Report is a 3-vector; no blended score. See gauntlet-test.json for the rules.
Discloses no internal systems; run it against your own model or server.

v1.1 field-test fixes: reasoning-token handling (--no-think,
--quality-max-tokens, reasoning_budget_exhausted), per-probe failure reasons,
and depth-probe context-truncation visibility from reported prompt tokens.
v1.1.1: depth probes use --depth-max-tokens (default 768) instead of 16.
v1.2.0-rc1 (test_version from gauntlet-test.json, fallback test-2): strict
JSON types, exact depth-word match, token-measured depth sizing inside a
262144-token window, honest truncation ("unknown" when prompt_tokens is
missing or 0), exit 0/1/2, and API-key redirect refusal.
v1.2.0-rc2: token rate measured on the depth filler at two lengths (delta),
--api-key wins over GAUNTLET_API_KEY and OPENAI_API_KEY (source named, never
the value), warning when gauntlet-test.json is missing, refused redirects say
why, and HTTP errors include a short snippet of the server's reply.
v1.2.0: independent audit by Mike Foley, Web3Vero (https://web3vero.com),
including his test suites and fixes for key redaction (escaped slashes and
keys split across the read limit), estimated truncation reported as
"unknown", calibration failure reasons, and a warning for a damaged
gauntlet-test.json. Also a short wait on a stalled HTTP error body, and
301/302/303 POST redirects refused even when no API key is set.
"""
import argparse
import json
import os
import random
import re
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SCRIPT_VERSION = "1.2.0"
RUNNER_VERSION = SCRIPT_VERSION
TEST_VERSION_FALLBACK = "test-2"
FULL_WINDOW_TOKENS = 262144
FULL_HEADROOM_TOKENS = 8192
FULL_PROMPT_TARGET_TOKENS = FULL_WINDOW_TOKENS - FULL_HEADROOM_TOKENS
TOKEN_RATE_FALLBACK = 0.5
SMOKE_CONTEXT_CHARS = 240000
TRUNCATION_RATIO = 0.8
CALIBRATION_CHARS = 400
KNOWN_AXES = ("quality", "depth", "speed")
REASONS = ("ok", "reasoning_budget_exhausted", "json_parse_error",
           "contract_mismatch", "http_error", "empty_content", "needle_miss")
DEPTH_QUESTION = (
    "\n\nQuestion: what is the gauntlet key named above? Answer with just the word."
)
_WARNED_REASONING = False


def clip(text, n):
    text = text or ""
    return text if len(text) <= n else text[:n] + "...[truncated]"


class _RefuseAuthRedirect(urllib.request.HTTPRedirectHandler):
    """Do not follow a redirect that would carry an Authorization header,
    or a 301/302/303 that would turn a POST into a GET and drop the body."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.has_header("Authorization"):
            return None
        if (req.get_method() == "POST" and code in (301, 302, 303)):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _redact(text, api_key):
    """Remove the key in every form a server may echo it."""
    if api_key:
        escaped = json.dumps(api_key)[1:-1]
        for form in {api_key, escaped, escaped.replace("/", "\\/"),
                     urllib.parse.quote(api_key, safe="")}:
            text = text.replace(form, "[redacted]")
    return text


def _safe_err(exc, api_key):
    text = str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (301, 302, 303, 307, 308):
            if api_key:
                text += " (redirect refused because an API key was set)"
            elif exc.code in (301, 302, 303):
                text += (" (redirect refused on POST to avoid dropping"
                         " request body)")
        snippet = getattr(exc, "gauntlet_body_snippet", "")
        if snippet:
            text += "; server said: " + snippet
    return _redact(text, api_key)


def _limit_error_body_wait(exc, timeout):
    """Do not let a stalled HTTP error body hold the request for the full timeout."""
    try:
        sock = exc.fp.fp.raw._sock
    except Exception:
        return
    try:
        cap = 5.0 if timeout is None else min(float(timeout), 5.0)
        current = sock.gettimeout()
        if current is None or current > cap:
            sock.settimeout(cap)
    except Exception:
        pass


def _body_snippet(exc, api_key, limit=200, timeout=None):
    """First part of an HTTP error body, whitespace-collapsed and key-redacted."""
    try:
        _limit_error_body_wait(exc, timeout)
        # Read past the limit by more than any echoed key, so none is cut in half.
        raw = exc.read(4096 + 6 * len(api_key or ""))
    except Exception:
        return ""
    text = _redact(raw.decode("utf-8", "replace"), api_key)[:4096]
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "..."


def _warn_reasoning_once():
    global _WARNED_REASONING
    if _WARNED_REASONING:
        return
    _WARNED_REASONING = True
    print("warning: --no-think set but the server returned reasoning text",
          file=sys.stderr)


def warn_plain_http(base_url, api_key):
    """Warn before a key goes to a non-localhost plain-http URL. Never print the key."""
    if not api_key:
        return
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme != "http":
        return
    host = (parsed.hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1") or host.startswith("127."):
        return
    print("warning: sending an API key over plain http to a non-localhost host",
          file=sys.stderr)


def load_test_version():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "gauntlet-test.json")
    problem = "not found next to gauntlet.py"
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        version = data.get("test_version") if type(data) is dict else None
        if type(version) is str and version:
            return version
        problem = "has no test_version"
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        problem = "could not be read"
    print(f"warning: gauntlet-test.json {problem}; "
          f"using embedded default test version {TEST_VERSION_FALLBACK}",
          file=sys.stderr)
    return TEST_VERSION_FALLBACK


def resolve_api_key(flag_value):
    """--api-key wins, then GAUNTLET_API_KEY, then OPENAI_API_KEY.

    Returns (key, source_name). The source name is safe to print; the key is not.
    """
    if flag_value:
        return flag_value, "--api-key"
    for name in ("GAUNTLET_API_KEY", "OPENAI_API_KEY"):
        value = os.environ.get(name)
        if value:
            return value, name
    return "", "none"


def _open(req, timeout, api_key):
    try:
        opener = urllib.request.build_opener(_RefuseAuthRedirect)
        return opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        exc.gauntlet_body_snippet = _body_snippet(exc, api_key, timeout=timeout)
        raise


def chat(base_url, model, messages, max_tokens=300, timeout=180, api_key="",
         no_think=False):
    url = base_url.rstrip("/") + "/chat/completions"
    payload = {"model": model, "messages": messages,
               "temperature": 0, "max_tokens": max_tokens}
    if no_think:
        payload["think"] = False
        payload["reasoning_effort"] = "none"
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url, data=body, headers=headers)
    t0 = time.time()
    with _open(req, timeout, api_key) as response:
        data = json.loads(response.read().decode())
    dt = time.time() - t0
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    text = msg.get("content") or ""
    reasoning = msg.get("reasoning") or msg.get("reasoning_content") or ""
    usage = data.get("usage") if type(data.get("usage")) is dict else {}
    # Keep a present 0. Do not treat it as "missing" and do not coerce it to None.
    if "prompt_tokens" in usage:
        prompt_tokens = usage.get("prompt_tokens")
    else:
        prompt_tokens = data.get("prompt_eval_count")
    completion_tokens = usage.get("completion_tokens", data.get("eval_count"))
    tps = ((completion_tokens or len(text.split()) * 1.3) / dt) if dt > 0 else 0.0
    reasoning_returned = bool(no_think and str(reasoning).strip())
    if reasoning_returned:
        _warn_reasoning_once()
    return {"text": text, "reasoning": reasoning, "tps": tps,
            "finish_reason": choice.get("finish_reason"),
            "prompt_tokens": prompt_tokens,
            "no_think_reasoning_returned": reasoning_returned,
            "raw": json.dumps({"content": text, "reasoning": reasoning})}


def _probe_entry(reason, result=None, verbose=False):
    entry = {"reason": reason}
    if result is not None:
        entry["finish_reason"] = result["finish_reason"]
        entry["content_chars"] = len(result["text"])
        entry["reasoning_chars"] = len(result["reasoning"])
        if result.get("no_think_reasoning_returned"):
            entry["no_think_reasoning_returned"] = True
        if verbose:
            entry["content_clip"] = clip(result["text"], 300)
            entry["reasoning_clip"] = clip(result["reasoning"], 200)
    return entry


def _quality_n(obj):
    return (type(obj) is dict and set(obj) == {"n", "s"}
            and type(obj["n"]) is int and obj["n"] == 7
            and type(obj["s"]) is str and obj["s"] == "ok")


def _quality_items(obj):
    if type(obj) is not dict or set(obj) != {"items"}:
        return False
    items = obj["items"]
    return (type(items) is list and len(items) == 2
            and all(type(item) is str for item in items)
            and items == ["alpha", "beta"])


def _quality_bool(obj):
    # type() is bool, not isinstance: bool is a subclass of int, so 1 must fail.
    if type(obj) is not dict or set(obj) != {"a"}:
        return False
    inner = obj["a"]
    return (type(inner) is dict and set(inner) == {"b"}
            and type(inner["b"]) is bool and inner["b"] is True)


def _quality_answer(obj):
    return (type(obj) is dict and set(obj) == {"answer"}
            and type(obj["answer"]) is int and obj["answer"] == 42)


def axis_quality(base_url, model, timeout, api_key="", max_tokens=512,
                 no_think=False, verbose=False):
    probes = [
        ('Reply with JSON only, no prose: {"n": <the integer 7>, "s": "ok"}',
         _quality_n),
        ('Reply with JSON only: {"items": ["alpha","beta"]}',
         _quality_items),
        ('Reply with JSON only: {"a": {"b": true}}',
         _quality_bool),
        ('Reply with JSON only, exactly one key "answer" holding the integer 42.',
         _quality_answer),
    ]
    results = []
    for prompt, check in probes:
        try:
            result = chat(base_url, model, [{"role": "user", "content": prompt}],
                          max_tokens=max_tokens, timeout=timeout, api_key=api_key,
                          no_think=no_think)
        except Exception as exc:
            results.append({"reason": "http_error", "error": _safe_err(exc, api_key)})
            continue
        cleaned = re.sub(r"^```(?:json)?|```$", "", result["text"].strip(),
                         flags=re.M).strip()
        if (not result["text"].strip() and result["reasoning"]
                and result["finish_reason"] == "length"):
            reason = "reasoning_budget_exhausted"
        elif not cleaned:
            reason = "empty_content"
        else:
            try:
                parsed = json.loads(cleaned)
            except ValueError:
                reason = "json_parse_error"
            else:
                try:
                    ok = check(parsed)
                except (ValueError, TypeError):
                    reason = "json_parse_error"
                else:
                    reason = "ok" if ok else "contract_mismatch"
        results.append(_probe_entry(reason, result, verbose))
    ok = sum(1 for entry in results if entry["reason"] == "ok")
    return {"pass": ok, "probes": len(probes),
            "score": round(ok / len(probes), 2), "results": results}


def filler(n_chars, rng):
    out, total, i = [], 0, 0
    while total < n_chars:
        i += 1
        line = f"Filler line {i:07d} carrying calibration value {rng.randint(1000, 9999)}. "
        out.append(line)
        total += len(line)
    return "".join(out)[:n_chars]


def calibration_prompt():
    unit = "token-rate calibration. "
    text = unit * (CALIBRATION_CHARS // len(unit))
    if len(text) < CALIBRATION_CHARS:
        text += "x" * (CALIBRATION_CHARS - len(text))
    return text[:CALIBRATION_CHARS]


def _needle(word):
    return f"The gauntlet key is {word}. "


def depth_filler_chars(target_tokens, rate):
    """Filler size so filler + longest needle + question lands on the token target."""
    overhead = len(_needle("perihelion")) + len(DEPTH_QUESTION)
    return max(1, int(target_tokens / rate) - overhead)


def measure_token_rate(base_url, model, timeout, api_key, no_think):
    sample = filler(3000, random.Random(20260710))
    counts = []
    try:
        for size in (1000, 3000):
            result = chat(base_url, model, [{"role": "user", "content": sample[:size]}],
                          max_tokens=16, timeout=timeout, api_key=api_key, no_think=no_think)
            counts.append(result["prompt_tokens"])
    except Exception as exc:
        return (TOKEN_RATE_FALLBACK, "estimate",
                "estimate: calibration request failed; used 0.5 tokens per char; "
                + _safe_err(exc, api_key))
    if any(type(c) is not int or c <= 0 for c in counts) or counts[1] <= counts[0]:
        return (TOKEN_RATE_FALLBACK, "estimate", "estimate: calibration prompt_tokens unavailable; used 0.5 tokens per char")
    return (counts[1] - counts[0]) / 2000, "measured", None


def exact_word(text, word):
    """Strip leading and trailing whitespace and punctuation, then compare."""
    core = (text or "").strip(string.whitespace + string.punctuation)
    return core.casefold() == word.casefold()


def truncation_flag(prompt_tokens, expected):
    if type(prompt_tokens) is not int or prompt_tokens <= 0:
        return "unknown"
    if prompt_tokens < TRUNCATION_RATIO * expected:
        return True
    return False


def axis_depth(base_url, model, context_chars, timeout, api_key="",
               no_think=False, verbose=False, max_tokens=768, rate=None,
               rate_source="estimate", rate_note=None, target_tokens=None):
    if rate is None or rate <= 0:
        rate = TOKEN_RATE_FALLBACK
        rate_source = "estimate"
    rng = random.Random(20261227)
    words = ["kestrel", "larkspur", "perihelion"]
    positions = [0.2, 0.55, 0.85]
    results = []
    for word, pos in zip(words, positions):
        body = filler(context_chars, rng)
        cut = int(len(body) * pos)
        ctx = body[:cut] + _needle(word) + body[cut:]
        prompt = ctx + DEPTH_QUESTION
        entry = {"input_chars": len(prompt)}
        try:
            result = chat(base_url, model, [{"role": "user", "content": prompt}],
                          max_tokens=max_tokens, timeout=timeout, api_key=api_key,
                          no_think=no_think)
        except Exception as exc:
            results.append({**entry, "reason": "http_error",
                            "error": _safe_err(exc, api_key)})
            continue
        if (not result["text"].strip() and result["reasoning"]
                and result["finish_reason"] == "length"):
            entry["reason"] = "reasoning_budget_exhausted"
        elif not result["text"].strip():
            entry["reason"] = "empty_content"
        else:
            entry["reason"] = "ok" if exact_word(result["text"], word) else "needle_miss"
        expected = len(prompt) * rate
        prompt_tokens = result["prompt_tokens"]
        entry["prompt_tokens"] = prompt_tokens if type(prompt_tokens) is int else None
        entry["expected_tokens_approx"] = round(expected)
        entry["context_truncated_suspected"] = (
            truncation_flag(prompt_tokens, expected)
            if rate_source == "measured" else "unknown")
        entry.update({key: value for key, value
                      in _probe_entry(entry["reason"], result, verbose).items()
                      if key != "reason"})
        results.append(entry)
    ok = sum(1 for entry in results if entry["reason"] == "ok")
    report = {"pass": ok, "probes": len(results),
              "score": round(ok / len(results), 2) if results else 0.0,
              "context_chars": context_chars,
              "token_rate": rate,
              "token_rate_source": rate_source,
              "target_prompt_tokens": target_tokens,
              "results": results}
    if rate_note:
        report["token_rate_note"] = rate_note
    return report


def axis_speed(base_url, model, timeout, api_key="", no_think=False):
    tpss, results = [], []
    prompt = ("Count from 1 upward, one number per line, without stopping, "
              "until 400.")
    for _ in range(2):
        try:
            result = chat(base_url, model, [{"role": "user", "content": prompt}],
                          max_tokens=600, timeout=timeout, api_key=api_key,
                          no_think=no_think)
            tpss.append(result["tps"])
            entry = {"reason": "ok"}
            if result.get("no_think_reasoning_returned"):
                entry["no_think_reasoning_returned"] = True
            results.append(entry)
        except Exception as exc:
            tpss.append(0.0)
            results.append({"reason": "http_error", "error": _safe_err(exc, api_key)})
    # Two sorted probes: len//2 would return the max, so report the midpoint.
    return {"median_tps": round(sum(tpss) / len(tpss), 1),
            "probes": len(tpss), "results": results}


def _die(message):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(2)


def _validate(args):
    axes = [item.strip().lower() for item in args.axes.split(",") if item.strip()]
    bad = [item for item in axes if item not in KNOWN_AXES]
    if not axes or bad:
        _die("unknown --axes value: " + (", ".join(bad) if bad else "(empty)"))
    if args.context_chars is not None and args.context_chars < 1:
        _die("--context-chars must be >= 1")
    if args.context_tokens is not None and args.context_tokens < 1:
        _die("--context-tokens must be >= 1")
    return axes


def _depth_size(args, rate):
    """--context-chars wins, then --context-tokens, then --full, else smoke."""
    if args.context_chars is not None:
        return args.context_chars, None
    if args.context_tokens is not None:
        return depth_filler_chars(args.context_tokens, rate), args.context_tokens
    if args.full:
        return (depth_filler_chars(FULL_PROMPT_TARGET_TOKENS, rate),
                FULL_PROMPT_TARGET_TOKENS)
    return SMOKE_CONTEXT_CHARS, None


def _all_http(axes):
    saw = False
    for axis in axes:
        if axis is None:
            continue
        for entry in axis.get("results") or []:
            saw = True
            if entry.get("reason") != "http_error":
                return False
    return saw


def _reasoning_returned(*axes):
    for axis in axes:
        if axis is None:
            continue
        for entry in axis.get("results") or []:
            if entry.get("no_think_reasoning_returned"):
                return True
    return False


def _glove(quality, depth, speed, args):
    blockers = []
    if quality is not None and quality["score"] < args.min_quality:
        blockers.append("quality")
    if depth is not None:
        if depth["score"] < args.min_depth:
            blockers.append("depth")
        saw_truncated = False
        saw_unknown = False
        for entry in depth["results"]:
            suspected = entry.get("context_truncated_suspected")
            if suspected is True:
                saw_truncated = True
            elif suspected == "unknown":
                saw_unknown = True
        if saw_truncated:
            blockers.append("context_truncated")
        if args.full and saw_unknown:
            blockers.append("context_truncated_unknown")
    if speed is not None and args.min_tps > 0 and speed["median_tps"] < args.min_tps:
        blockers.append("speed")
    return (not blockers), blockers


def _summary(report):
    state = "gloved" if report["gloved"] else "not gloved"
    parts = [f"gauntlet {report['script_version']} ({report['test_version']}): {state}"]
    quality = report.get("quality_contract")
    depth = report.get("context_depth")
    speed = report.get("speed_envelope")
    if quality is not None:
        parts.append(f"quality {quality['score']}")
    if depth is not None:
        parts.append(f"depth {depth['score']}")
    if speed is not None:
        parts.append(f"speed {speed['median_tps']} tps")
    if report.get("glove_blockers"):
        parts.append("blockers " + ",".join(report["glove_blockers"]))
    print("; ".join(parts), file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(
        description="OGACS 3D Gauntlet public runner",
        epilog=("Exit 0 is gloved, exit 1 is not gloved, exit 2 is could-not-test "
                "(CLI or transport error). API key order: --api-key, then "
                "GAUNTLET_API_KEY, then OPENAI_API_KEY. Values are never printed."))
    parser.add_argument("--base-url", required=True,
                        help="OpenAI-compatible base, e.g. http://127.0.0.1:8000/v1")
    parser.add_argument("--model", required=True)
    parser.add_argument(
        "--api-key", default="",
        help=("Bearer token. This flag wins over GAUNTLET_API_KEY, which wins "
              "over OPENAI_API_KEY. The value is never printed."))
    parser.add_argument("--axes", default="quality,depth,speed",
                        help="comma-separated subset to run: quality,depth,speed")
    parser.add_argument(
        "--full", action="store_true",
        help=("size depth prompts inside a 262144-token window with completion "
              "headroom (253952 prompt tokens). Ignored when --context-chars or "
              "--context-tokens is set. Unknown truncation blocks the glove only "
              "when this flag is set."))
    parser.add_argument("--context-chars", type=int, default=None,
                        help="depth filler size in chars (overrides --context-tokens and --full)")
    parser.add_argument(
        "--context-tokens", type=int, default=None,
        help=("depth prompt token target, sized with the measured tokens-per-char "
              "rate. Used when --context-chars is omitted."))
    parser.add_argument("--min-tps", type=float, default=0,
                        help="declared speed envelope; 0 does not gate the glove")
    parser.add_argument("--min-quality", type=float, default=0.75,
                        help="glove threshold for quality_contract score")
    parser.add_argument("--min-depth", type=float, default=0.67,
                        help="glove threshold for context_depth score")
    parser.add_argument("--declare-vram-mb", type=int, default=0,
                        help="declared VRAM envelope (self-reported; reported, not verified)")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument(
        "--no-think", action="store_true",
        help=('send "think": false and "reasoning_effort": "none" '
              "(Ollama and other OpenAI-compatible servers)"))
    parser.add_argument("--quality-max-tokens", type=int, default=512,
                        help="completion budget for quality probes (default 512)")
    parser.add_argument("--depth-max-tokens", type=int, default=768,
                        help="completion budget for depth probes (default 768)")
    parser.add_argument("--verbose", action="store_true",
                        help="include truncated raw content/reasoning clips per probe")
    parser.add_argument("--json-out", default="",
                        help="also write the JSON report to this path; stdout stays JSON")
    args = parser.parse_args()
    axes = _validate(args)
    api_key, api_key_source = resolve_api_key(args.api_key)
    if api_key:
        print(f"API key source: {api_key_source}", file=sys.stderr)
    warn_plain_http(args.base_url, api_key)

    rate, rate_source, rate_note = TOKEN_RATE_FALLBACK, "estimate", None
    context_chars, target_tokens = None, None
    if "depth" in axes:
        rate, rate_source, rate_note = measure_token_rate(
            args.base_url, args.model, args.timeout, api_key, args.no_think)
        context_chars, target_tokens = _depth_size(args, rate)

    quality = (axis_quality(args.base_url, args.model, args.timeout, api_key,
                            max_tokens=args.quality_max_tokens,
                            no_think=args.no_think, verbose=args.verbose)
               if "quality" in axes else None)
    depth = (axis_depth(args.base_url, args.model, context_chars, args.timeout,
                        api_key, no_think=args.no_think, verbose=args.verbose,
                        max_tokens=args.depth_max_tokens, rate=rate,
                        rate_source=rate_source, rate_note=rate_note,
                        target_tokens=target_tokens)
             if "depth" in axes else None)
    speed = (axis_speed(args.base_url, args.model, args.timeout, api_key,
                        no_think=args.no_think)
             if "speed" in axes else None)

    ran = [axis for axis in (quality, depth, speed) if axis is not None]
    could_not_test = _all_http(ran)
    if could_not_test:
        gloved = False
        blockers = ["could_not_test"]
        exit_code = 2
    else:
        gloved, blockers = _glove(quality, depth, speed, args)
        exit_code = 0 if gloved else 1

    inside = None
    if speed is not None and args.min_tps > 0:
        inside = speed["median_tps"] >= args.min_tps
    report = {
        "script_version": SCRIPT_VERSION,
        "runner_version": RUNNER_VERSION,
        "test_version": load_test_version(),
        "model": args.model,
        "axes_run": axes,
        "options": {"no_think": args.no_think,
                    "quality_max_tokens": args.quality_max_tokens,
                    "depth_max_tokens": args.depth_max_tokens,
                    "verbose": args.verbose,
                    "full": args.full},
        "declared_envelope": {
            "vram_mb": args.declare_vram_mb or None,
            "min_tps": args.min_tps or None,
            "min_quality": args.min_quality,
            "min_depth": args.min_depth,
        },
        "quality_contract": quality,
        "context_depth": depth,
        "speed_envelope": ({**speed, "inside_declared": inside} if speed else None),
        "gloved": gloved,
        "glove_blockers": blockers,
        "no_think_reasoning_returned": _reasoning_returned(quality, depth, speed),
    }
    payload = json.dumps(report, indent=2) + "\n"
    if args.json_out:
        try:
            with open(args.json_out, "w", encoding="utf-8") as handle:
                handle.write(payload)
        except OSError as exc:
            _die(f"--json-out: {exc.strerror or exc}")
    sys.stdout.write(payload)
    _summary(report)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
