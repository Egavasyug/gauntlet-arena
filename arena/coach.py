"""The coach: after each verdict, decide what to do next, and say why.

It may change one thing only, the size of the model's memory window. The test, the
questions and the levels to beat never change, so a rematch is as hard as the first try.
The rules are plain code, not a model's opinion, so anyone can check a decision.
"""
CUT = "context truncated"


def lesson(entries, failure, similar):
    """What cured this failure before? Exact matches in our own records first, then Pinecone's near matches."""
    for entry in reversed(entries):
        cure = entry.get("cured")
        if cure and cure["failure"] == failure:
            return {"window": cure["window"], "trial_id": entry["trial_id"], "from": "own records"}
    for match in similar:
        # A near match must be close, and must have ended in a cure, before the coach acts on it.
        if match.get("cured_by_window") and match.get("match", 0) >= 85:
            return {"window": int(match["cured_by_window"]), "trial_id": match["trial_id"], "from": "Pinecone"}
    return None


def decide(verdict, failure, window, windows, known):
    """Return the next move: done, stop, or a rematch with a named window."""
    def move(name, why, **extra):
        return {"move": name, "why": why, **extra}

    if verdict == "GLOVED":
        return move("done", "It met every level.")
    if verdict == "NO TEST":
        return move("stop", "The model never answered, so there is nothing to coach.")
    if CUT in (failure or ""):
        bigger = [w for w in windows if window and w > window]
        if not bigger:
            return move("stop", "The prompt was cut, and there is no bigger window to try.")
        if known and known["window"] in bigger:
            return move("rematch", f"The {window:,}-token window cut the prompt. {known['window']:,} tokens cured this in "
                        f"trial {known['trial_id']}, so go straight there.", window=known["window"], learned_from=known)
        return move("rematch", f"The {window:,}-token window cut the prompt. Try {bigger[0]:,}.", window=bigger[0])
    if "depth" in (failure or ""):
        return move("stop", "It had room for the whole prompt and still missed facts. More memory won't help.")
    if "quality" in (failure or ""):
        return move("stop", "It broke the answer format. More memory won't help.")
    return move("stop", "It is too slow on this hardware.")
