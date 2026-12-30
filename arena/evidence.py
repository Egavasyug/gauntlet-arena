"""Evidence: open the ring's archive safely, seal it, sign it, chain it."""
import hashlib
import io
import json
import os
import subprocess
import tarfile
import zipfile

ALLOWED = {"report.json": 200_000, "exchanges.jsonl": 40_000_000, "ring.json": 20_000}
NAMESPACE = "gauntlet-arena"
SIGNER = "arena"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def dump(value):
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode()


def unpack(archive):
    """The ring ran an untrusted model, so take only three named files, with size limits."""
    files = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for member in tar:
            if member.name not in ALLOWED or not member.isfile() or member.size > ALLOWED[member.name]:
                raise ValueError("unexpected file from the ring")
            files[member.name] = tar.extractfile(member).read()
    if set(files) != set(ALLOWED):
        raise ValueError("the ring's archive is incomplete")
    return files


def make_key(folder):
    """An Ed25519 key made on the judge itself. It signs verdicts and opens nothing."""
    path = os.path.join(folder, "signing_key")
    if not os.path.exists(path):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", SIGNER, "-f", path],
                       check=True, stdin=subprocess.DEVNULL)
    with open(path + ".pub", encoding="utf-8") as handle:
        return path, " ".join(handle.read().split()[:2])


def seal(files, trial_id, at, previous, key_path, public_key):
    """Hash every file into a manifest, sign the manifest, zip it all."""
    manifest = dump({
        "schema": "gauntlet-arena/1", "trial_id": trial_id, "created_at": at,
        # Each manifest names the one before it, so a removed or edited trial shows.
        "previous_manifest_sha256": previous, "public_key": public_key,
        "files": {name: {"sha256": sha256(data), "bytes": len(data)} for name, data in files.items()}})
    signed = subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", key_path, "-n", NAMESPACE],
                            input=manifest, capture_output=True)
    if signed.returncode or b"BEGIN SSH SIGNATURE" not in signed.stdout:
        raise RuntimeError("signing failed")
    contents = {**files, "manifest.json": manifest, "manifest.json.sig": signed.stdout}
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name in sorted(contents):
            # A fixed date keeps the zip identical for identical contents.
            info = zipfile.ZipInfo(name, (2026, 12, 28, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(info, contents[name])
    return packed.getvalue(), sha256(manifest)
