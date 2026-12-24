"""Register the v3 model in the container's Ollama from the read-only GGUF mount, without copying weights.

Why not `ollama create`: Ollama 0.40.21 finds the existing blob (no upload) but then calls chtimes on it, which
fails on a read-only mount ("chtimes ...: read-only file system").

What we do instead: install the exact model record that `ollama create` produced for these models
(docker/ollama-model/<variant>/: manifest.json, config.json, params.json, copied byte for byte; ~0.8 KB, no
weights). The weights blob ($OLLAMA_MODELS/blobs/sha256-<gguf sha256>) is a symlink to the read-only GGUF.

    install  (before `ollama serve`):  verify GGUF sha256 (cached per size+mtime), verify the record's digests,
                                        write config/params/manifest blobs, symlink weights, link the manifest
    check    (after `ollama serve`):   /api/show must report the GGUF digest, renderer/parser gemma4 and the
                                        Modelfile parameters; the weights blob must still be a symlink
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

from .config import Settings

RECORD_DIR = Path(__file__).resolve().parent.parent / "docker" / "ollama-model"
# The parameters (config.MODELFILE_LINES) as /api/show reports them.
EXPECTED_PARAMS = {"num_ctx": "32768", "temperature": "1", "top_p": "0.95", "top_k": "64", "stop": '"<turn|>"'}


def _sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(16 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_blob(blobs: Path, data: bytes) -> str:
    d = _sha256_bytes(data)
    p = blobs / f"sha256-{d}"
    if p.is_symlink() or not p.is_file() or p.read_bytes() != data:
        if p.is_symlink() or p.exists():
            p.unlink()
        p.write_bytes(data)
    return d


def install(s: Settings) -> None:
    gguf = Path(os.getenv("KIO12_GGUF_MOUNT", "/models")) / s.gguf_file
    models = Path(os.getenv("OLLAMA_MODELS", "/ollama/models"))
    blobs = models / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    if not gguf.is_file():
        raise SystemExit(f"GGUF for variant {s.variant} not found at {gguf} (mount KIO12_GGUF_DIR read-only at /models)")

    # 1. the mounted file is the expected GGUF (hash once per size+mtime; 7-13 GB)
    st = gguf.stat()
    marker = models.parent / f"verified-{s.gguf_sha256}.json"
    stamp = {"size": st.st_size, "mtime": int(st.st_mtime)}
    if not (marker.is_file() and json.loads(marker.read_text()) == stamp):
        print(f"[setup] hashing {gguf.name} ({st.st_size / 1e9:.1f} GB) ...", flush=True)
        digest = _sha256_file(gguf)
        if digest != s.gguf_sha256:
            raise SystemExit(f"sha256 mismatch for {gguf.name}: {digest} != expected {s.gguf_sha256}")
        marker.write_text(json.dumps(stamp))
    print(f"[setup] GGUF ok: {gguf.name} sha256 {s.gguf_sha256[:12]}", flush=True)

    # 2. the model record (exact bytes of the `ollama create` output)
    rec = RECORD_DIR / s.variant
    manifest_b, config_b, params_b = ((rec / n).read_bytes() for n in ("manifest.json", "config.json", "params.json"))
    m = json.loads(manifest_b)
    layers = {l["mediaType"]: l for l in m["layers"]}
    model_layer = layers["application/vnd.ollama.image.model"]
    checks = {
        "config digest": m["config"]["digest"] == "sha256:" + _sha256_bytes(config_b),
        "params digest": layers["application/vnd.ollama.image.params"]["digest"] == "sha256:" + _sha256_bytes(params_b),
        "model digest": model_layer["digest"] == "sha256:" + s.gguf_sha256,
        "model size": model_layer["size"] == st.st_size,
        "renderer/parser": json.loads(config_b).get("renderer") == "gemma4" == json.loads(config_b).get("parser"),
    }
    bad = [k for k, ok in checks.items() if not ok]
    if bad:
        raise SystemExit(f"model record for {s.variant} inconsistent: {bad}")
    _write_blob(blobs, config_b)
    _write_blob(blobs, params_b)
    manifest_digest = _write_blob(blobs, manifest_b)

    # 3. weights: symlink to the read-only mount (no copy)
    wblob = blobs / f"sha256-{s.gguf_sha256}"
    if wblob.is_symlink() and os.readlink(wblob) != str(gguf):
        wblob.unlink()
    if wblob.exists() and not wblob.is_symlink():
        raise SystemExit(f"{wblob} is a regular file (a copy of the weights); remove the volume and restart")
    if not wblob.is_symlink():
        wblob.symlink_to(gguf)

    # 4. name -> manifest, laid out as Ollama 0.40.21 does (manifests-v2/<host>/<ns>/<name>/<tag> -> blob)
    link = models / "manifests-v2" / "ollama.com" / "library" / s.model_name / "latest"
    link.parent.mkdir(parents=True, exist_ok=True)
    target = f"../../../../blobs/sha256-{manifest_digest}"
    if link.is_symlink() or link.exists():
        if link.is_symlink() and os.readlink(link) == target:
            target = ""
        else:
            link.unlink()
    if target:
        link.symlink_to(target)
    print(f"[setup] installed {s.model_name} (manifest {manifest_digest[:12]})", flush=True)


def _api(url: str, path: str, body: dict | None = None, timeout: float = 30) -> dict:
    req = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def check(s: Settings, wait_s: float = 120) -> None:
    t0 = time.time()
    while True:
        try:
            _api(s.ollama_url, "/api/version", timeout=3)
            break
        except Exception:  # noqa: BLE001
            if time.time() - t0 > wait_s:
                raise SystemExit(f"ollama did not start within {wait_s}s")
            time.sleep(1)
    show = _api(s.ollama_url, "/api/show", {"model": s.model_name})
    mf_lines = set(show.get("modelfile", "").splitlines())
    got = {}
    for line in show.get("parameters", "").splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            got[parts[0]] = parts[1].strip()
    problems = []
    if not any(l.startswith("FROM ") and l.endswith(f"sha256-{s.gguf_sha256}") for l in mf_lines):
        problems.append("FROM is not the GGUF blob")
    if not {"RENDERER gemma4", "PARSER gemma4"} <= mf_lines:
        problems.append("renderer/parser")
    problems += [f"{k}={got.get(k)!r}" for k, v in EXPECTED_PARAMS.items() if got.get(k) != v]
    wblob = Path(os.getenv("OLLAMA_MODELS", "/ollama/models")) / "blobs" / f"sha256-{s.gguf_sha256}"
    if not wblob.is_symlink():
        problems.append("weights blob is not a symlink (copy?)")
    if problems:
        raise SystemExit(f"[setup] model check failed: {problems}")
    print(f"[setup] model ready in ollama: {s.model_name} (variant {s.variant}, thinking={'thinking' in show.get('capabilities', [])})",
          flush=True)


if __name__ == "__main__":
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    if step == "install":
        install(Settings())
    elif step == "check":
        check(Settings())
    else:
        raise SystemExit("usage: python -m kio12.model_setup install|check")
