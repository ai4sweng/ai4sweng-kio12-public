"""model_setup.install(): record install + weights symlink, no copy; refuses inconsistent records."""
import hashlib
import json

import pytest

from kio12 import config as C
from kio12 import model_setup


def _fake(tmp_path, monkeypatch, *, size_ok=True):
    gguf_bytes = b"GGUF-fake-weights" * 100
    sha = hashlib.sha256(gguf_bytes).hexdigest()
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "fake.gguf").write_bytes(gguf_bytes)
    config_b = b'{"renderer":"gemma4","parser":"gemma4"}'
    params_b = b'{"num_ctx":32768}'
    manifest = {"config": {"digest": "sha256:" + hashlib.sha256(config_b).hexdigest()},
                "layers": [{"mediaType": "application/vnd.ollama.image.model", "digest": "sha256:" + sha,
                            "size": len(gguf_bytes) if size_ok else 1},
                           {"mediaType": "application/vnd.ollama.image.params",
                            "digest": "sha256:" + hashlib.sha256(params_b).hexdigest()}]}
    rec = tmp_path / "rec" / "fake"
    rec.mkdir(parents=True)
    (rec / "manifest.json").write_bytes(json.dumps(manifest).encode())
    (rec / "config.json").write_bytes(config_b)
    (rec / "params.json").write_bytes(params_b)
    monkeypatch.setitem(C.VARIANTS, "fake", {"model_name": "kio12-fake", "gguf_file": "fake.gguf", "gguf_sha256": sha})
    monkeypatch.setattr(model_setup, "RECORD_DIR", tmp_path / "rec")
    monkeypatch.setenv("KIO12_GGUF_MOUNT", str(tmp_path / "models"))
    monkeypatch.setenv("OLLAMA_MODELS", str(tmp_path / "ollama" / "models"))
    monkeypatch.setenv("KIO12_MODEL_VARIANT", "fake")
    return sha


def test_install_links_weights_and_manifest(tmp_path, monkeypatch):
    sha = _fake(tmp_path, monkeypatch)
    model_setup.install(C.Settings())
    blobs = tmp_path / "ollama" / "models" / "blobs"
    w = blobs / f"sha256-{sha}"
    assert w.is_symlink() and w.resolve() == (tmp_path / "models" / "fake.gguf")
    link = tmp_path / "ollama/models/manifests-v2/ollama.com/library/kio12-fake/latest"
    assert link.is_symlink() and json.loads(link.read_bytes())["layers"][0]["digest"] == "sha256:" + sha
    model_setup.install(C.Settings())  # idempotent


def test_install_rejects_wrong_size(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch, size_ok=False)
    with pytest.raises(SystemExit):
        model_setup.install(C.Settings())


def test_install_rejects_wrong_gguf(tmp_path, monkeypatch):
    _fake(tmp_path, monkeypatch)
    (tmp_path / "models" / "fake.gguf").write_bytes(b"other")
    with pytest.raises(SystemExit):
        model_setup.install(C.Settings())
