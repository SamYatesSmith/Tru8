"""B3: one pinned embedding model, baked at build time, and no OpenTelemetry.

audit/2026-12-03_b3_dead_weight_design.md (T2, T4).
"""

import ast
import asyncio
import re
import sys
import types
from pathlib import Path

from app.core import ml_models
from app.services import embeddings

BACKEND = Path(__file__).resolve().parents[2]


def test_the_model_revision_is_a_full_commit_hash():
    """A branch or tag name can move; only a 40-hex commit pins the weights,
    and only a commit hash loads from cache under HF_HUB_OFFLINE."""
    assert re.fullmatch(r"[0-9a-f]{40}", ml_models.EMBEDDING_MODEL_REVISION)
    assert ml_models.EMBEDDING_MODEL == "all-MiniLM-L6-v2"


def test_ml_models_stays_stdlib_only():
    """The Dockerfile copies ml_models.py alone into the model-bake layer,
    before requirements are importable by our package; it must import nothing."""
    tree = ast.parse((BACKEND / "app/core/ml_models.py").read_text(encoding="utf-8"))
    assert not [
        n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
    ]


def test_the_service_loads_exactly_the_pinned_revision(monkeypatch):
    seen = {}

    class FakeST:
        def __init__(self, name, revision=None):
            seen["args"] = (name, revision)

    fake = types.ModuleType("sentence_transformers")
    fake.SentenceTransformer = FakeST
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake)

    class FakeRedis:
        async def ping(self):
            return True

    monkeypatch.setattr(embeddings.redis, "from_url", lambda *a, **k: FakeRedis())
    asyncio.run(embeddings.EmbeddingService().initialize())
    assert seen["args"] == (
        ml_models.EMBEDDING_MODEL,
        ml_models.EMBEDDING_MODEL_REVISION,
    )


def test_the_build_script_bakes_the_same_pin():
    tree = ast.parse(
        (BACKEND / "scripts/download_models.py").read_text(encoding="utf-8")
    )
    froms = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.ImportFrom) and n.module == "app.core.ml_models"
    ]
    assert froms and {a.name for a in froms[0].names} == {
        "EMBEDDING_MODEL",
        "EMBEDDING_MODEL_REVISION",
    }
    src = (BACKEND / "scripts/download_models.py").read_text(encoding="utf-8")
    assert "CrossEncoder" not in src  # downloaded, never loaded (B3)


def test_the_entrypoint_no_longer_downloads_at_boot():
    assert "download_models" not in (BACKEND / "entrypoint.sh").read_text(
        encoding="utf-8"
    )


def test_the_image_runs_offline_from_a_baked_model():
    df = (BACKEND / "Dockerfile").read_text(encoding="utf-8")
    assert "HF_HUB_OFFLINE=1" in df and "TRANSFORMERS_OFFLINE=1" in df
    assert "SENTENCE_TRANSFORMERS_HOME=/opt/tru8-models/st" in df
    assert "torchvision" not in df.replace("# torchvision is gone", "")
    # Offline must be set AFTER the bake and BEFORE the app code is copied.
    assert (
        df.index("download_models.py")
        < df.index("HF_HUB_OFFLINE=1")
        < df.index("COPY . .")
    )


def test_no_opentelemetry_left_in_our_code():
    """OpenTelemetry wrapped every request and outgoing call and exported
    nothing (issues log #43). B3 removed it; it must not creep back unused."""
    assert not (BACKEND / "app/core/tracing.py").exists()
    hits = []
    for root in ("app", "scripts", "main.py", "alembic", "tru8_mcp"):
        path = BACKEND / root
        for f in [path] if path.is_file() else path.rglob("*.py"):
            if "__pycache__" in f.parts or any(p.startswith("dist") for p in f.parts):
                continue
            if "opentelemetry" in f.read_text(encoding="utf-8"):
                hits.append(str(f.relative_to(BACKEND)))
    assert not hits, f"OpenTelemetry referenced in: {hits}"
