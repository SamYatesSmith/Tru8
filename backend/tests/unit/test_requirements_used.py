"""No unused production dependencies (B3, founder rule 2026-12-03: "We
absolutely MUST NOT allow unused leeches").

Every package named in ``requirements.txt`` must either be imported by our own
code (app/, scripts/, main.py, alembic/, tru8_mcp/) or be listed in INDIRECT
with the reason it is needed without an import; and every extra (``pkg[x]``)
must be listed in EXTRAS with its reason. Before B3, requirements.txt carried
onnxruntime, spaCy + its English model, tldextract and six OpenTelemetry
packages, and the ``mcp[cli]`` and ``uvicorn[standard]`` extras pulled in
more: installed in production, used nowhere
(audit/2026-12-03_b3_dead_weight_design.md, issues log #43-44).

Imports are credited by FULL dotted path against each distribution's RECORD
(the files it installed), longest prefix first. Namespace packages are why:
``opentelemetry`` is shared by many distributions, so crediting by top-level
name would let one used OpenTelemetry package keep every other one alive.

Known limits (design §T1): an import inside a dead module, or inside
``try/except ImportError``, still counts as use. The image's lock check
(.github/scripts/lock_matches_image.py) covers the transitive side.
"""

import ast
from importlib import metadata
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

BACKEND = Path(__file__).resolve().parents[2]
CODE_ROOTS = ["app", "scripts", "main.py", "alembic", "tru8_mcp"]

# Needed at runtime without any `import` in our code. Each entry says why.
INDIRECT = {
    "asyncpg": "SQLAlchemy async driver, named in DATABASE_URL (postgresql+asyncpg)",
    "psycopg2-binary": "SQLAlchemy sync driver (database.py postgresql+psycopg2 URL)",
    "python-multipart": "Starlette's request.form() parser for /checks/upload",
    "uvicorn": "the ASGI server entrypoint.sh execs",
    "httptools": "uvicorn's fast HTTP parser (its http='auto' picks it up); "
    "kept from uvicorn[standard] when the extra was split (B3)",
    "uvloop": "uvicorn's event loop on Linux (loop='auto'); kept from "
    "uvicorn[standard] when the extra was split (B3)",
    "pydyf": "WeasyPrint's PDF backend, pinned <0.12 for WeasyPrint 62.3",
    "scikit-learn": "a hard requirement of sentence-transformers 2.3.1",
}

# Every extra a requirement asks for, with the reason. An extra installs
# packages our code never names, so it is a leech unless justified.
EXTRAS = {
    ("pyjwt", "crypto"): "cryptography for RS256/ES256 Clerk JWKS verification",
}


def _requirements() -> list[Requirement]:
    reqs = []
    for raw in (BACKEND / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            reqs.append(Requirement(line))
    return reqs


def _applies(req: Requirement) -> bool:
    return req.marker is None or req.marker.evaluate()


def _imports() -> set[str]:
    """Every absolute import in our code, as full dotted paths. For
    ``from a.b import c`` both ``a.b`` and ``a.b.c`` (c may be a submodule)."""
    paths = set()
    for root in CODE_ROOTS:
        path = BACKEND / root
        files = [path] if path.is_file() else path.rglob("*.py")
        for f in files:
            if any(p.startswith("dist") or p == "__pycache__" for p in f.parts):
                continue
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    paths.update(a.name for a in node.names)
                elif (
                    isinstance(node, ast.ImportFrom) and node.module and not node.level
                ):
                    paths.add(node.module)
                    paths.update(f"{node.module}.{a.name}" for a in node.names)
    return paths


def _module_owners(dist_names) -> dict[str, set[str]]:
    """Dotted module path -> distributions whose RECORD installs it."""
    owners: dict[str, set[str]] = {}
    for name in dist_names:
        dist = metadata.distribution(name)
        assert dist.files is not None, f"{name} has no RECORD; cannot map its modules"
        for f in dist.files:
            parts = f.parts
            if not parts or parts[0] == ".." or "__pycache__" in parts:
                continue
            if any(p.endswith((".dist-info", ".data")) for p in parts):
                continue
            leaf = parts[-1]
            if leaf.endswith(".py"):
                stem = leaf[:-3]
            elif leaf.endswith((".so", ".pyd")):
                stem = leaf.split(".", 1)[0]
            else:
                continue
            mod = list(parts[:-1]) + ([] if stem == "__init__" else [stem])
            if mod:
                owners.setdefault(".".join(mod), set()).add(canonicalize_name(name))
    return owners


def _used(owners: dict[str, set[str]], imports: set[str]) -> set[str]:
    used = set()
    for path in imports:
        parts = path.split(".")
        for i in range(len(parts), 0, -1):  # longest prefix first
            hit = owners.get(".".join(parts[:i]))
            if hit:
                used |= hit
                break
    return used


@pytest.fixture(scope="module")
def state():
    reqs = [r for r in _requirements() if _applies(r)]
    for r in reqs:
        try:
            metadata.distribution(r.name)
        except metadata.PackageNotFoundError:
            pytest.fail(f"{r.name} is required but not installed; cannot judge its use")
    owners = _module_owners(r.name for r in reqs)
    return reqs, _used(owners, _imports())


def test_every_production_dependency_is_used(state):
    reqs, used = state
    indirect = {canonicalize_name(n) for n in INDIRECT}
    unused = sorted(
        r.name
        for r in reqs
        if canonicalize_name(r.name) not in used
        and canonicalize_name(r.name) not in indirect
    )
    assert not unused, (
        f"requirements.txt installs packages nothing uses: {unused}. Remove them "
        "(and their lock entries), or add them to INDIRECT with the reason."
    )


def test_every_extra_is_justified():
    asked = {(canonicalize_name(r.name), e) for r in _requirements() for e in r.extras}
    unjustified = sorted(asked - EXTRAS.keys())
    assert not unjustified, (
        f"requirements.txt asks for extras with no recorded reason: {unjustified}. "
        "Drop the extra, or add it to EXTRAS with the reason."
    )
    stale = sorted(EXTRAS.keys() - asked)
    assert not stale, f"EXTRAS lists extras no longer asked for: {stale}"


def test_indirect_reasons_are_not_stale(state):
    _, used = state
    required = {canonicalize_name(r.name) for r in _requirements()}
    stale = [n for n in INDIRECT if canonicalize_name(n) not in required]
    assert not stale, f"INDIRECT lists packages no longer required: {stale}"
    imported = [n for n in INDIRECT if canonicalize_name(n) in used]
    assert (
        not imported
    ), f"INDIRECT lists packages our code imports directly: {imported}"


def test_namespace_packages_are_credited_per_distribution():
    """The reason for RECORD mapping: a namespace import credits only the
    distribution that installs that exact submodule."""
    owners = {
        "opentelemetry.trace": {"opentelemetry-api"},
        "opentelemetry.instrumentation.fastapi": {
            "opentelemetry-instrumentation-fastapi"
        },
        "opentelemetry.instrumentation.httpx": {"opentelemetry-instrumentation-httpx"},
        "PIL": {"pillow"},
    }
    used = _used(owners, {"opentelemetry", "opentelemetry.trace", "PIL.Image"})
    assert used == {"opentelemetry-api", "pillow"}
