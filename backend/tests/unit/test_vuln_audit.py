"""Unit tests for .github/scripts/vuln_audit.py (P0.5 supply-chain watch).

The script gates the weekly dependency audit (.github/workflows/audit.yml). It
lives outside backend/ (it audits the npm tree too), so it is imported by path.
No network: OSV is replaced by a fake fetcher.
"""

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / ".github" / "scripts" / "vuln_audit.py"


@pytest.fixture(scope="module")
def va():
    spec = importlib.util.spec_from_file_location("vuln_audit", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations through it
    spec.loader.exec_module(mod)
    return mod


TODAY = dt.date(2026, 12, 2)


def _allow(va, packages=(), advisories=()):
    return va.load_allowlist(
        {"packages": list(packages), "advisories": list(advisories)}
    )


def _pkg(name, version, eco="pypi", review_by="2026-12-31", phase="B2"):
    return {
        "ecosystem": eco,
        "name": name,
        "version": version,
        "reason": "test",
        "phase": phase,
        "review_by": review_by,
    }


def _adv(id_, review_by="2026-12-31", **kw):
    return {"id": id_, "reason": "test", "phase": "X", "review_by": review_by, **kw}


def _finding(
    va, pkg="pillow", ver="10.3.0", id_="PYSEC-1", aliases=(), sev="high", eco="pypi"
):
    return va.Finding(eco, pkg, ver, id_, list(aliases), sev)


# ---------------------------------------------------------------- python input


def test_python_input_adds_dockerfile_torch_pins_and_strips(va):
    constraints = "\n".join(
        [
            "# header comment",
            "",
            "aiofiles==23.2.1",
            "foo==1.0+cpu  # trailing comment",
            "-r other.txt",
        ]
    )
    dockerfile = (
        "RUN pip install --no-cache-dir \\\n"
        "    torch==2.5.1+cpu \\\n"
        "    torchvision==0.20.1+cpu \\\n"
        "    --index-url https://download.pytorch.org/whl/cpu\n"
        "RUN pip install --no-cache-dir setuptools==84.2.1\n"
    )
    lines = va.build_python_input(constraints, dockerfile)
    assert lines == [
        "aiofiles==23.2.1",
        "foo==1.0",
        "setuptools==84.2.1",
        "torch==2.5.1",
        "torchvision==0.20.1",
    ]


def test_python_input_refuses_a_direct_url_line(va):
    """Fail closed: a direct-URL pin cannot be audited, so it must not vanish."""
    with pytest.raises(ValueError, match="direct URL"):
        va.build_python_input(
            "a==1\nen-core-web-sm @ https://example.invalid/x.whl\n",
            "RUN pip install torch==2.5.1+cpu torchvision==0.20.1+cpu\n",
        )


def test_npm_advisory_without_severity_counts_as_high(va):
    assert va._npm_severity(None) == "high"
    assert va._npm_severity("moderate") == "moderate"


def test_python_input_fails_when_dockerfile_loses_torch(va):
    with pytest.raises(ValueError, match="torch"):
        va.build_python_input("a==1\n", "RUN pip install setuptools==84.2.1\n")


def test_python_input_fails_when_dockerfile_loses_setuptools(va):
    """B3: setuptools ships outside the lock (a torch runtime need) and once
    carried a HIGH, so the audit must keep seeing its pin."""
    with pytest.raises(ValueError, match="setuptools"):
        va.build_python_input("a==1\n", "RUN pip install torch==2.5.1+cpu\n")


def test_python_input_torchvision_is_optional(va):
    """B3 removed torchvision; a Dockerfile without it is valid."""
    df = "RUN pip install torch==2.5.1+cpu\nRUN pip install setuptools==84.2.1\n"
    assert va.build_python_input("a==1\n", df) == [
        "a==1",
        "setuptools==84.2.1",
        "torch==2.5.1",
    ]


def test_python_input_conflicting_pin_fails(va):
    df = "torch==2.5.1+cpu torchvision==0.20.1+cpu setuptools==84.2.1"
    with pytest.raises(ValueError, match="constraints.txt pins torch==2.6.0"):
        va.build_python_input("torch==2.6.0\n", df)
    # the same pin in both places is fine and not duplicated
    assert va.build_python_input("torch==2.5.1\n", df) == [
        "torch==2.5.1",
        "setuptools==84.2.1",
        "torchvision==0.20.1",
    ]


def test_python_input_reads_the_real_dockerfile(va):
    lines = va.build_python_input(
        (REPO / "backend" / "constraints.txt").read_text(encoding="utf-8"),
        (REPO / "backend" / "Dockerfile").read_text(encoding="utf-8"),
    )
    names = [l.split("==")[0] for l in lines]
    assert "torch" in names and "setuptools" in names
    assert "torchvision" not in names  # B3 removed it
    assert all("==" in l and "@" not in l and "+" not in l for l in lines)


# ---------------------------------------------------------------- parsing


def test_parse_pip_audit_dedupes_and_normalises(va):
    data = {
        "dependencies": [
            {
                "name": "PyJWT",
                "version": "2.8.0",
                "vulns": [
                    {"id": "PYSEC-1", "aliases": ["GHSA-aaaa-bbbb-cccc"]},
                    {"id": "PYSEC-1", "aliases": ["GHSA-aaaa-bbbb-cccc"]},
                ],
            },
            {"name": "skipped", "skip_reason": "not on PyPI"},
        ]
    }
    fs = va.parse_pip_audit(data)
    assert [(f.package, f.version, f.id) for f in fs] == [("pyjwt", "2.8.0", "PYSEC-1")]
    assert va.pip_audit_skips(data) == ["skipped: not on PyPI"]


def test_parse_pip_audit_rejects_failed_run(va):
    with pytest.raises(ValueError):
        va.parse_pip_audit({"error": "boom"})


def test_parse_npm_audit_follows_advisory_objects_and_skips_strings(va):
    audit = {
        "vulnerabilities": {
            "next": {
                "nodes": ["node_modules/next"],
                "via": [
                    {
                        "source": 1,
                        "name": "next",
                        "severity": "critical",
                        "url": "https://github.com/advisories/GHSA-2464-fhr4-w9xw",
                    },
                    "postcss",
                ],
            },
            "postcss": {
                "nodes": ["node_modules/next/node_modules/postcss"],
                "via": [
                    {
                        "source": 2,
                        "name": "postcss",
                        "severity": "moderate",
                        "url": "https://github.com/advisories/GHSA-qx2v-qp2m-jg93",
                    },
                ],
            },
            "@sentry/node": {
                "nodes": ["node_modules/@sentry/node"],
                "via": ["missing-pkg"],
            },
        }
    }
    lock = {
        "packages": {
            "node_modules/next": {"version": "14.2.35"},
            "node_modules/next/node_modules/postcss": {"version": "8.4.31"},
            "node_modules/@sentry/node": {"version": "10.53.1"},
        }
    }
    fs, warnings = va.parse_npm_audit(audit, lock)
    got = sorted((f.package, f.version, f.id, f.severity) for f in fs)
    assert got == [
        ("next", "14.2.35", "GHSA-2464-fhr4-w9xw", "critical"),
        ("postcss", "8.4.31", "GHSA-qx2v-qp2m-jg93", "moderate"),
    ]
    assert any("missing-pkg" in w for w in warnings)


def test_parse_npm_audit_one_finding_per_installed_version(va):
    audit = {
        "vulnerabilities": {
            "fflate": {
                "nodes": ["node_modules/a/node_modules/fflate", "node_modules/fflate"],
                "via": [
                    {
                        "source": 9,
                        "name": "fflate",
                        "severity": "high",
                        "url": "https://x/GHSA-2222-3333-4444",
                    }
                ],
            }
        }
    }
    lock = {
        "packages": {
            "node_modules/a/node_modules/fflate": {"version": "0.4.8"},
            "node_modules/fflate": {"version": "0.7.4"},
        }
    }
    fs, _ = va.parse_npm_audit(audit, lock)
    assert sorted(f.version for f in fs) == ["0.4.8", "0.7.4"]


# ---------------------------------------------------------------- severity


class FakeOsv:
    def __init__(self, table):
        self.table = table
        self.calls = []

    def __call__(self, ghsa):
        self.calls.append(ghsa)
        v = self.table.get(ghsa, "missing")
        if isinstance(v, Exception):
            raise v
        if v == "missing":
            return None  # 404
        return (
            {"database_specific": {"severity": v}} if v else {"database_specific": {}}
        )


def test_severity_from_osv_takes_highest_ghsa_and_caches(va):
    fake = FakeOsv(
        {"GHSA-aaaa-aaaa-aaaa": "MODERATE", "GHSA-bbbb-bbbb-bbbb": "CRITICAL"}
    )
    osv = va.OsvSeverity(fetch=fake, pause=0)
    f1 = _finding(
        va,
        id_="PYSEC-1",
        aliases=["GHSA-aaaa-aaaa-aaaa", "GHSA-bbbb-bbbb-bbbb"],
        sev="unknown",
    )
    f2 = _finding(
        va, pkg="torch", id_="PYSEC-2", aliases=["GHSA-aaaa-aaaa-aaaa"], sev="unknown"
    )
    va.assign_python_severity([f1, f2], osv)
    assert (f1.severity, f2.severity) == ("critical", "moderate")
    assert sorted(fake.calls) == [
        "GHSA-aaaa-aaaa-aaaa",
        "GHSA-bbbb-bbbb-bbbb",
    ]  # cached


@pytest.mark.parametrize(
    "table,aliases,note",
    [
        ({}, ["CVE-2025-1"], "no GHSA alias"),  # nothing to look up
        ({}, ["GHSA-cccc-cccc-cccc"], "not on OSV"),  # 404
        ({"GHSA-cccc-cccc-cccc": None}, ["GHSA-cccc-cccc-cccc"], "no OSV rating"),
        (
            {"GHSA-cccc-cccc-cccc": OSError("down")},
            ["GHSA-cccc-cccc-cccc"],
            "OSV error",
        ),
    ],
)
def test_unknown_severity_is_high(va, table, aliases, note):
    f = _finding(va, id_="PYSEC-9", aliases=aliases, sev="unknown")
    va.assign_python_severity([f], va.OsvSeverity(fetch=FakeOsv(table), pause=0))
    assert f.severity == "high"
    assert note in f.severity_note


def test_osv_retries_once_then_breaker_opens(va):
    calls = []

    def flaky(g):
        calls.append(g)
        if len(calls) == 1:
            raise OSError("blip")
        return {"database_specific": {"severity": "LOW"}}

    osv = va.OsvSeverity(fetch=flaky, pause=0)
    assert osv.lookup("GHSA-dddd-dddd-dddd") == ("low", "OSV")  # one blip absorbed
    assert osv.errors == 0

    def dead(g):
        raise OSError("down")

    osv = va.OsvSeverity(fetch=dead, pause=0, breaker=3)
    for g in ("GHSA-1111-1111-1111", "GHSA-2222-2222-2222", "GHSA-3333-3333-3333"):
        assert osv.lookup(g)[0] is None
    assert osv.down
    assert osv.lookup("GHSA-4444-4444-4444") == (None, "OSV down")  # no more requests


# ---------------------------------------------------------------- allowlist


def test_package_entry_covers_exact_version_only(va):
    entries = _allow(va, [_pkg("Pillow", "10.3.0")])
    hit = _finding(va, pkg="pillow", ver="10.3.0")
    miss = _finding(va, pkg="pillow", ver="13.0.0")
    other_eco = _finding(va, pkg="pillow", ver="10.3.0", eco="npm")
    r = va.evaluate([hit, miss, other_eco], entries, TODAY)
    assert hit.covered_by and not miss.covered_by and not other_eco.covered_by
    assert r.uncovered == [miss, other_eco]
    assert not r.ok


def test_advisory_entry_matches_id_or_any_alias(va):
    entries = _allow(va, advisories=[_adv("cve-2025-32434")])
    by_alias = _finding(
        va,
        pkg="torch",
        id_="PYSEC-2025-41",
        aliases=["CVE-2025-32434", "GHSA-53q9-r3pm-6pq6"],
    )
    by_id = _finding(va, pkg="torch", id_="CVE-2025-32434")
    other = _finding(va, pkg="torch", id_="PYSEC-2025-99")
    r = va.evaluate([by_alias, by_id, other], entries, TODAY)
    assert by_alias.covered_by and by_id.covered_by
    assert r.uncovered == [other]


def test_advisory_entry_scoped_to_package(va):
    entries = _allow(
        va, advisories=[_adv("GHSA-aaaa-bbbb-cccc", ecosystem="npm", package="next")]
    )
    f_next = _finding(va, pkg="next", eco="npm", id_="GHSA-aaaa-bbbb-cccc")
    f_other = _finding(va, pkg="sharp", eco="npm", id_="GHSA-aaaa-bbbb-cccc")
    va.evaluate([f_next, f_other], entries, TODAY)
    assert f_next.covered_by and not f_other.covered_by


def test_only_high_and_critical_fail(va):
    fs = [
        _finding(va, id_=f"X-{s}", sev=s)
        for s in ("low", "moderate", "high", "critical")
    ]
    r = va.evaluate(fs, [], TODAY)
    assert sorted(f.severity for f in r.uncovered) == ["critical", "high"]


def test_expired_entry_fails_even_when_it_matches(va):
    entries = _allow(va, [_pkg("pillow", "10.3.0", review_by="2026-12-01")])
    f = _finding(va)
    r = va.evaluate([f], entries, TODAY)
    assert r.uncovered == []
    assert [e.label for e in r.expired] == ["pypi:pillow==10.3.0"]
    assert "EXPIRED" in f.covered_by
    assert not r.ok


def test_review_by_today_is_not_expired(va):
    r = va.evaluate(
        [_finding(va)],
        _allow(va, [_pkg("pillow", "10.3.0", review_by="2026-12-02")]),
        TODAY,
    )
    assert r.ok


def test_stale_entry_warns_but_passes(va):
    entries = _allow(va, [_pkg("pillow", "10.3.0"), _pkg("nltk", "3.10.3")])
    r = va.evaluate([_finding(va)], entries, TODAY)
    assert r.ok
    assert [e.label for e in r.stale] == ["pypi:nltk==3.10.3"]


@pytest.mark.parametrize(
    "doc,msg",
    [
        ({"packages": [{**_pkg("a", "1"), "revew_by": "2027-01-01"}]}, "unknown keys"),
        (
            {
                "packages": [
                    {k: v for k, v in _pkg("a", "1").items() if k != "review_by"}
                ]
            },
            "missing keys",
        ),
        ({"packages": [_pkg("a", "1", eco="maven")]}, "ecosystem"),
        ({"packages": [_pkg("a", "1", review_by="soon")]}, "not a YYYY-MM-DD"),
        ({"advisories": [_adv("X", package="next")]}, "needs 'ecosystem'"),
        ({"pakages": []}, "top level"),
    ],
)
def test_malformed_allowlist_is_rejected(va, doc, msg):
    with pytest.raises(ValueError, match=msg):
        va.load_allowlist(doc)


def test_yaml_dates_and_quoted_versions(va):
    doc = yaml.safe_load(
        "packages:\n"
        "  - {ecosystem: pypi, name: soupsieve, version: '2.10', reason: r, phase: p, review_by: 2026-12-16}\n"
    )
    (e,) = va.load_allowlist(doc)
    assert e.review_by == dt.date(2026, 12, 16) and e.version == "2.10"


def test_repo_allowlist_is_valid_and_bounded(va):
    """The committed allowlist parses, and no HIGH/CRITICAL acceptance is dated
    beyond the plan's horizon (2027-01-31)."""
    entries = va.load_allowlist(
        yaml.safe_load(
            (REPO / ".github" / "vuln-allowlist.yml").read_text(encoding="utf-8")
        )
    )
    assert entries
    assert all(e.review_by <= dt.date(2027, 1, 31) for e in entries)


# ---------------------------------------------------------------- end to end


def test_cli_check_end_to_end(va, tmp_path, monkeypatch, capsys):
    pip = {
        "dependencies": [
            {
                "name": "torch",
                "version": "2.5.1",
                "vulns": [
                    {
                        "id": "PYSEC-2025-41",
                        "aliases": ["CVE-2025-32434", "GHSA-53q9-r3pm-6pq6"],
                    }
                ],
            }
        ]
    }
    npm = {"vulnerabilities": {}}
    (tmp_path / "pip.json").write_text(json.dumps(pip))
    (tmp_path / "npm.json").write_text(json.dumps(npm))
    (tmp_path / "lock.json").write_text(json.dumps({"packages": {}}))
    allow = tmp_path / "allow.yml"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(
        va.OsvSeverity,
        "_http_get",
        staticmethod(lambda g: {"database_specific": {"severity": "CRITICAL"}}),
    )
    args = [
        "check",
        "--pip-json",
        str(tmp_path / "pip.json"),
        "--npm-json",
        str(tmp_path / "npm.json"),
        "--npm-lock",
        str(tmp_path / "lock.json"),
        "--allowlist",
        str(allow),
        "--today",
        "2026-12-02",
    ]

    allow.write_text("packages: []\n")
    assert va.main(args) == 1
    out = capsys.readouterr().out
    assert "NOT COVERED" in out and "pypi:torch==2.5.1" in out and "CRITICAL" in out

    allow.write_text(yaml.safe_dump({"packages": [_pkg("torch", "2.5.1", phase="B8")]}))
    assert va.main(args) == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "GHSA-53q9-r3pm-6pq6" in out
    assert "| CRITICAL | pypi | torch | 2.5.1 |" in summary.read_text()

    allow.write_text(
        yaml.safe_dump({"packages": [_pkg("torch", "2.5.1", review_by="2026-11-30")]})
    )
    assert va.main(args) == 1
    assert "EXPIRED allowlist entries" in capsys.readouterr().out


def test_cli_check_fails_when_pip_audit_skipped_a_package(va, tmp_path, capsys):
    """Fail closed: a package pip-audit could not audit is an unknown, not a pass."""
    pip = {"dependencies": [{"name": "mystery", "skip_reason": "not on PyPI"}]}
    (tmp_path / "pip.json").write_text(json.dumps(pip))
    (tmp_path / "npm.json").write_text(json.dumps({"vulnerabilities": {}}))
    (tmp_path / "lock.json").write_text(json.dumps({"packages": {}}))
    (tmp_path / "allow.yml").write_text("packages: []\n")
    rc = va.main(
        [
            "check",
            "--pip-json",
            str(tmp_path / "pip.json"),
            "--npm-json",
            str(tmp_path / "npm.json"),
            "--npm-lock",
            str(tmp_path / "lock.json"),
            "--allowlist",
            str(tmp_path / "allow.yml"),
            "--today",
            "2026-12-02",
        ]
    )
    assert rc == 1
    assert "pip-audit skipped mystery" in capsys.readouterr().out
