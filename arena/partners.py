"""Box, Pinecone and GitHub, each through a Fly connector.

Every partner is optional: a failure is reported on the verdict's receipt and
never changes the verdict itself.
"""
import json
import urllib.error
import uuid

from . import connectors

INDEX = "gauntlet-arena"
PINECONE = {"X-Pinecone-API-Version": "2025-10"}
FOLDER = "Gauntlet Arena"


def attempt(work, *args):
    try:
        return {"status": "done", **(work(*args) or {})}
    except connectors.NotConnected as error:
        return {"status": "not connected", "detail": str(error)}
    except urllib.error.HTTPError as error:
        return {"status": "failed", "detail": f"HTTP {error.code}"}
    except Exception as error:
        return {"status": "failed", "detail": type(error).__name__}


# Pinecone: "have we seen this failure before?"

def _embed(base, text, kind):
    reply = connectors.call("POST", base + "/embed", {
        "model": "llama-text-embed-v2", "parameters": {"input_type": kind, "dimension": 384},
        "inputs": [{"text": text}]}, PINECONE)
    return reply["data"][0]["values"]


def recall(text):
    base = connectors.find("pinecone")
    # Ask for plenty: a cure is filed under the same words as the failures it fixed, so a few results could miss it.
    found = connectors.call("POST", f"{base}/indexes/{INDEX}/query", {
        "vector": _embed(base, text, "query"), "topK": 50, "includeMetadata": True}, PINECONE)
    return {"similar": [{"trial_id": m["id"], "match": round(m["score"] * 100), **(m.get("metadata") or {})}
                        for m in found.get("matches") or []]}


def remember(trial_id, text, metadata):
    base = connectors.find("pinecone")
    connectors.call("POST", f"{base}/indexes/{INDEX}/vectors/upsert", {"vectors": [
        {"id": trial_id, "values": _embed(base, text, "passage"), "metadata": metadata}]}, PINECONE)


def make_index():
    base = connectors.find("pinecone")
    connectors.call("POST", base + "/indexes", {
        "name": INDEX, "dimension": 384, "metric": "cosine",
        "spec": {"serverless": {"cloud": "aws", "region": "us-east-1"}}}, PINECONE)


# Box: the evidence archive

def archive(name, data):
    base = connectors.find("box")
    root = connectors.call("GET", base + "/2.0/folders/0/items?limit=100")
    ours = next((e for e in root["entries"] if e["type"] == "folder" and e["name"] == FOLDER), None)
    # Fly's Box connection can reach the whole account, so refuse any account that holds other files.
    if root["total_count"] > (1 if ours else 0):
        raise connectors.NotConnected("the Box account is not empty; use a new one")
    folder = ours["id"] if ours else connectors.call(
        "POST", base + "/2.0/folders", {"name": FOLDER, "parent": {"id": "0"}})["id"]
    edge = uuid.uuid4().hex
    attributes = json.dumps({"name": name, "parent": {"id": folder}})
    body = (f'--{edge}\r\nContent-Disposition: form-data; name="attributes"\r\n\r\n{attributes}\r\n'
            f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/zip\r\n\r\n").encode() + data + f"\r\n--{edge}--\r\n".encode()
    # Fly's gateway has its own upload path and refuses Box's usual one.
    saved = connectors.call("POST", base + "/upload/files/content", raw=body, timeout=60,
                            headers={"Content-Type": "multipart/form-data; boundary=" + edge})
    entry = saved["entries"][0]
    return {"file": name, "file_id": entry["id"], "sha1": entry.get("sha1")}


# GitHub: the public verdict

def comment(repo, issue, text):
    base = connectors.find("github")
    # Not repeated on a timeout: a second try could post the verdict twice.
    reply = connectors.call("POST", f"{base}/repos/{repo}/issues/{issue}/comments", {"body": text}, timeout=30)
    return {"url": reply["html_url"]}
