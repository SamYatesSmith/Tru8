#!/usr/bin/env python3
"""Weekly dependency vulnerability gate (P0.5, audit/2026-12-02_p0_safety_net_design.md).

Two subcommands, both run by .github/workflows/audit.yml:

  python-input  Build pip-audit's input: backend/constraints.txt (every pinned
                backend package) plus the torch and setuptools pins (and
                torchvision, if pinned) read from backend/Dockerfile
                (constraints.txt excludes them, so without this pip-audit
                never sees them; B3 added setuptools, which ships outside the
                lock and once carried a HIGH). Direct-URL lines and +local
                version suffixes are stripped (pip-audit --disable-pip rejects
                the first; the second can defeat OSV version matching).

  check         Judge pip-audit JSON + `npm audit --json` against
                .github/vuln-allowlist.yml. Fails (exit 1) on any HIGH/CRITICAL
                advisory the allowlist does not cover, on any allowlist entry
                past its review_by date, and on a malformed allowlist. Warns
                (no failure) on entries that matched nothing.

Severity: npm audit reports it. pip-audit does not, so each Python advisory's
GHSA alias is looked up on OSV (database_specific.severity). No GHSA alias, no
rating, or OSV unreachable -> HIGH (fail-safe: an unknown is never waved
through).

Standard library + PyYAML only, so it runs on a bare runner.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import yaml

SEVERITIES = ["unknown", "info", "low", "moderate", "high", "critical"]
FAILING = {"high", "critical"}
_SEV_ALIASES = {"medium": "moderate", "none": "info"}

OSV_URL = "https://api.osv.dev/v1/vulns/{}"
GHSA_RE = re.compile(r"GHSA(-[0-9a-z]{4}){3}", re.I)

ENTRY_PACKAGE_KEYS = {"ecosystem", "name", "version", "reason", "phase", "review_by"}
ENTRY_ADVISORY_KEYS = {"id", "ecosystem", "package", "reason", "phase", "review_by"}
ECOSYSTEMS = {"pypi", "npm"}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def norm_name(ecosystem: str, name: str) -> str:
    """PyPI names compare by PEP 503 normal form; npm names are exact."""
    if ecosystem == "pypi":
        return re.sub(r"[-_.]+", "-", name).lower()
    return name


def norm_severity(value) -> str:
    s = str(value or "").strip().lower()
    s = _SEV_ALIASES.get(s, s)
    return s if s in SEVERITIES else "unknown"


def _npm_severity(value) -> str:
    """npm always rates an advisory; if it ever does not, count it as HIGH
    (fail closed), as the Python side does for an unrated advisory."""
    s = norm_severity(value)
    return "high" if s == "unknown" else s


def sev_rank(s: str) -> int:
    return SEVERITIES.index(s)


def ghsa_ids(*values) -> list[str]:
    out = []
    for v in values:
        for m in GHSA_RE.finditer(v or ""):
            g = "GHSA" + m.group(0)[4:].lower()
            if g not in out:
                out.append(g)
    return out


# --------------------------------------------------------------------------
# python-input
# --------------------------------------------------------------------------

_LOCAL_RE = re.compile(r"^(\S+?==[^\s;#+]+)\+[^\s;#]+")
_DOCKER_PIN_RE = re.compile(
    r"(?<![\w.-])(torch|torchvision|setuptools)==([0-9][^\s\\;#]*)"
)
# Must be pinned in the Dockerfile; torchvision is read if present (B3 removed it).
_DOCKER_REQUIRED = {"torch", "setuptools"}


def _strip_local(line: str) -> str:
    return _LOCAL_RE.sub(r"\1", line)


def build_python_input(constraints_text: str, dockerfile_text: str) -> list[str]:
    """Return pip-audit requirement lines. Raises ValueError when the Dockerfile
    no longer pins torch and setuptools (the audit would silently lose them)."""
    lines: list[str] = []
    names: dict[str, str] = {}
    for raw in constraints_text.splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        if " @ " in line or "://" in line:
            # pip-audit --disable-pip cannot audit a direct URL; dropping it
            # quietly would leave a shipped package unaudited (fail closed).
            raise ValueError(
                f"constraints line is a direct URL and cannot be audited: {line!r}"
            )
        line = _strip_local(line)
        name = norm_name("pypi", re.split(r"[=<>!~;\[ ]", line, 1)[0])
        names[name] = line
        lines.append(line)

    docker_pins = {}
    for m in _DOCKER_PIN_RE.finditer(dockerfile_text):
        version = m.group(2).split("+", 1)[0]
        prev = docker_pins.get(m.group(1))
        if prev and prev != version:
            raise ValueError(f"Dockerfile pins {m.group(1)} twice ({prev}, {version})")
        docker_pins[m.group(1)] = version
    missing = _DOCKER_REQUIRED - docker_pins.keys()
    if missing:
        raise ValueError(
            "backend/Dockerfile no longer pins "
            + ", ".join(sorted(missing))
            + " as name==version; update vuln_audit.py so the audit keeps seeing what ships"
        )
    for pkg, version in sorted(docker_pins.items()):
        line = f"{pkg}=={version}"
        if pkg in names:
            if names[pkg] != line:
                raise ValueError(
                    f"constraints.txt pins {names[pkg]} but the Dockerfile ships {line}"
                )
            continue
        lines.append(line)
    return lines


# --------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------


@dataclass
class Finding:
    ecosystem: str
    package: str
    version: str
    id: str
    aliases: list[str] = field(default_factory=list)
    severity: str = "unknown"
    severity_note: str = ""
    covered_by: str = ""

    @property
    def ids(self) -> set[str]:
        return {self.id.upper(), *(a.upper() for a in self.aliases)}

    @property
    def display_id(self) -> str:
        g = ghsa_ids(self.id, *self.aliases)
        return (
            self.id
            if not g or g[0].upper() == self.id.upper()
            else f"{self.id} ({g[0]})"
        )


def parse_pip_audit(data: dict) -> list[Finding]:
    if not isinstance(data, dict) or "dependencies" not in data:
        raise ValueError(
            "pip-audit JSON has no 'dependencies' key - did pip-audit fail?"
        )
    out = []
    seen = set()  # pip-audit can list one advisory twice for a package
    for dep in data["dependencies"]:
        if dep.get("skip_reason"):
            continue
        for v in dep.get("vulns", []):
            key = (norm_name("pypi", dep["name"]), dep["version"], v["id"])
            if key in seen:
                continue
            seen.add(key)
            out.append(
                Finding(
                    ecosystem="pypi",
                    package=norm_name("pypi", dep["name"]),
                    version=dep["version"],
                    id=v["id"],
                    aliases=list(v.get("aliases") or []),
                )
            )
    return out


def pip_audit_skips(data: dict) -> list[str]:
    return [
        f"{d['name']}: {d['skip_reason']}"
        for d in data.get("dependencies", [])
        if d.get("skip_reason")
    ]


def parse_npm_audit(data: dict, lock: dict) -> tuple[list[Finding], list[str]]:
    """npm audit (report v2). Each `vulnerabilities` entry lists in `via` either
    advisory objects (the advisory is on this package) or plain strings (this
    package is only vulnerable THROUGH that dependency, which has its own entry
    carrying the advisory). Strings are therefore skipped - after checking that
    the named entry exists, so nothing is lost."""
    if not isinstance(data, dict) or "vulnerabilities" not in data:
        raise ValueError(
            "npm audit JSON has no 'vulnerabilities' key - did npm audit fail?"
        )
    vulns = data["vulnerabilities"]
    pkgs = (lock or {}).get("packages", {})
    warnings = []
    seen = set()
    out = []
    for key, entry in vulns.items():
        versions = sorted(
            {pkgs.get(n, {}).get("version") for n in entry.get("nodes", [])} - {None}
        )
        if not versions:
            versions = ["?"]
            warnings.append(
                f"npm: no installed version found in package-lock.json for {key} ({entry.get('nodes')})"
            )
        for via in entry.get("via", []):
            if isinstance(via, str):
                if via not in vulns:
                    warnings.append(
                        f"npm: {key} is vulnerable via {via}, which has no entry of its own"
                    )
                continue
            url = via.get("url") or ""
            g = ghsa_ids(url)
            adv_id = g[0] if g else f"npm-{via.get('source')}"
            pkg = via.get("name") or key
            for ver in versions:
                k = (pkg, ver, adv_id)
                if k in seen:
                    continue
                seen.add(k)
                out.append(
                    Finding(
                        ecosystem="npm",
                        package=pkg,
                        version=ver,
                        id=adv_id,
                        aliases=(
                            [str(via.get("source"))]
                            if via.get("source") is not None
                            else []
                        ),
                        severity=_npm_severity(via.get("severity")),
                        severity_note="npm",
                    )
                )
    return out, warnings


# --------------------------------------------------------------------------
# Severity lookup (OSV)
# --------------------------------------------------------------------------


class OsvSeverity:
    """GHSA -> severity via OSV, cached for the run. One retry per lookup; after
    three consecutive lookups fail, OSV is treated as down for the rest of the
    run (every remaining unknown is HIGH) and a single warning says so."""

    def __init__(
        self, fetch=None, retries: int = 1, breaker: int = 3, pause: float = 2.0
    ):
        self._fetch = fetch or self._http_get
        self._retries = retries
        self._breaker = breaker
        self._pause = pause
        self._cache: dict[str, tuple[str | None, str]] = {}
        self._consecutive_failures = 0
        self.down = False
        self.errors = 0

    @staticmethod
    def _http_get(ghsa: str):
        req = urllib.request.Request(
            OSV_URL.format(ghsa), headers={"User-Agent": "vuln-audit-ci"}
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise

    def lookup(self, ghsa: str) -> tuple[str | None, str]:
        """(severity or None, note). None = no rating available."""
        if ghsa in self._cache:
            return self._cache[ghsa]
        if self.down:
            return None, "OSV down"
        last = None
        for attempt in range(self._retries + 1):
            try:
                doc = self._fetch(ghsa)
                self._consecutive_failures = 0
                if doc is None:
                    res = (None, "not on OSV")
                else:
                    raw = (doc.get("database_specific") or {}).get("severity")
                    sev = norm_severity(raw)
                    res = (sev, "OSV") if sev != "unknown" else (None, "no OSV rating")
                self._cache[ghsa] = res
                return res
            except Exception as e:  # network, JSON, timeout
                last = e
                if attempt < self._retries and self._pause:
                    time.sleep(self._pause)
        self.errors += 1
        self._consecutive_failures += 1
        if self._consecutive_failures >= self._breaker:
            self.down = True
        res = (None, f"OSV error: {type(last).__name__}")
        self._cache[ghsa] = res
        return res

    def prefetch(self, ghsas, workers: int = 8):
        todo = [g for g in dict.fromkeys(ghsas) if g not in self._cache]
        if workers <= 1 or len(todo) <= 1:
            for g in todo:
                self.lookup(g)
            return
        with ThreadPoolExecutor(workers) as ex:
            list(ex.map(self.lookup, todo))


def assign_python_severity(findings: list[Finding], osv: OsvSeverity) -> None:
    osv.prefetch(
        [
            g
            for f in findings
            if f.ecosystem == "pypi"
            for g in ghsa_ids(f.id, *f.aliases)
        ]
    )
    for f in findings:
        if f.ecosystem != "pypi":
            continue
        gs = ghsa_ids(f.id, *f.aliases)
        if not gs:
            f.severity, f.severity_note = "high", "no GHSA alias -> HIGH"
            continue
        rated = []
        notes = []
        for g in gs:
            sev, note = osv.lookup(g)
            if sev:
                rated.append(sev)
            else:
                notes.append(note)
        if rated:
            f.severity = max(rated, key=sev_rank)
            f.severity_note = "OSV"
        else:
            f.severity, f.severity_note = "high", f"{notes[0]} -> HIGH"


# --------------------------------------------------------------------------
# Allowlist
# --------------------------------------------------------------------------


@dataclass
class Entry:
    kind: str  # "package" | "advisory"
    ecosystem: str | None
    name: str | None
    version: str | None
    id: str | None
    reason: str
    phase: str
    review_by: dt.date
    matched: int = 0

    @property
    def label(self) -> str:
        if self.kind == "package":
            return f"{self.ecosystem}:{self.name}=={self.version}"
        scope = f" on {self.ecosystem}:{self.name}" if self.name else ""
        return f"{self.id}{scope}"

    def covers(self, f: Finding) -> bool:
        if self.ecosystem and self.ecosystem != f.ecosystem:
            return False
        if self.kind == "package":
            return (
                norm_name(f.ecosystem, self.name) == f.package
                and str(self.version) == f.version
            )
        if self.name and norm_name(f.ecosystem, self.name) != f.package:
            return False
        return self.id.upper() in f.ids


def _date(value, where: str) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        raise ValueError(f"{where}: review_by {value!r} is not a YYYY-MM-DD date")


def load_allowlist(doc) -> list[Entry]:
    doc = doc or {}
    if not isinstance(doc, dict) or set(doc) - {"packages", "advisories"}:
        raise ValueError(
            "allowlist: top level must hold only 'packages' and 'advisories'"
        )
    entries = []
    for i, e in enumerate(doc.get("packages") or []):
        where = f"allowlist packages[{i}]"
        if not isinstance(e, dict):
            raise ValueError(f"{where}: not a mapping")
        extra, missing = set(e) - ENTRY_PACKAGE_KEYS, ENTRY_PACKAGE_KEYS - set(e)
        if extra or missing:
            raise ValueError(
                f"{where}: unknown keys {sorted(extra)} / missing keys {sorted(missing)}"
            )
        eco = str(e["ecosystem"]).lower()
        if eco not in ECOSYSTEMS:
            raise ValueError(f"{where}: ecosystem must be one of {sorted(ECOSYSTEMS)}")
        entries.append(
            Entry(
                "package",
                eco,
                norm_name(eco, str(e["name"])),
                str(e["version"]),
                None,
                str(e["reason"]),
                str(e["phase"]),
                _date(e["review_by"], where),
            )
        )
    for i, e in enumerate(doc.get("advisories") or []):
        where = f"allowlist advisories[{i}]"
        if not isinstance(e, dict):
            raise ValueError(f"{where}: not a mapping")
        required = {"id", "reason", "phase", "review_by"}
        extra, missing = set(e) - ENTRY_ADVISORY_KEYS, required - set(e)
        if extra or missing:
            raise ValueError(
                f"{where}: unknown keys {sorted(extra)} / missing keys {sorted(missing)}"
            )
        eco = str(e["ecosystem"]).lower() if e.get("ecosystem") else None
        if eco and eco not in ECOSYSTEMS:
            raise ValueError(f"{where}: ecosystem must be one of {sorted(ECOSYSTEMS)}")
        name = e.get("package")
        if name and not eco:
            raise ValueError(f"{where}: 'package' needs 'ecosystem'")
        entries.append(
            Entry(
                "advisory",
                eco,
                norm_name(eco, str(name)) if name else None,
                None,
                str(e["id"]),
                str(e["reason"]),
                str(e["phase"]),
                _date(e["review_by"], where),
            )
        )
    return entries


# --------------------------------------------------------------------------
# Evaluation + report
# --------------------------------------------------------------------------


@dataclass
class Result:
    findings: list[Finding]
    uncovered: list[Finding]
    expired: list[Entry]
    stale: list[Entry]
    warnings: list[str]

    @property
    def ok(self) -> bool:
        return not self.uncovered and not self.expired


def evaluate(
    findings: list[Finding],
    entries: list[Entry],
    today: dt.date,
    warnings: list[str] | None = None,
) -> Result:
    for f in findings:
        hits = [e for e in entries if e.covers(f)]
        for e in hits:
            e.matched += 1
        if hits:
            e = hits[0]
            f.covered_by = f"{e.label} [{e.phase}, review {e.review_by}]"
            if e.review_by < today:
                f.covered_by += " EXPIRED"
    uncovered = [f for f in findings if f.severity in FAILING and not f.covered_by]
    expired = [e for e in entries if e.review_by < today]
    stale = [e for e in entries if e.matched == 0]
    return Result(findings, uncovered, expired, stale, list(warnings or []))


def _counts(findings) -> str:
    c = {}
    for f in findings:
        c[f.severity] = c.get(f.severity, 0) + 1
    return ", ".join(f"{s} {c[s]}" for s in reversed(SEVERITIES) if s in c) or "none"


def render(result: Result, markdown: bool) -> str:
    rows = sorted(
        result.findings,
        key=lambda f: (-sev_rank(f.severity), f.ecosystem, f.package, f.version, f.id),
    )
    out = []
    status = "PASS" if result.ok else "FAIL"
    if markdown:
        out.append(f"## Dependency audit: {status}\n")
    else:
        out.append(f"Dependency audit: {status}")
    for eco in ("pypi", "npm"):
        fs = [f for f in result.findings if f.ecosystem == eco]
        pk = len({(f.package, f.version) for f in fs})
        out.append(
            f"{'- ' if markdown else '  '}{eco}: {len(fs)} advisories on {pk} package versions ({_counts(fs)})"
        )
    out.append("")

    def problems(title, items):
        if not items:
            return
        out.append(f"### {title}" if markdown else title)
        for line in items:
            out.append(f"- {line}" if markdown else f"  {line}")
        out.append("")

    problems(
        "NOT COVERED (HIGH/CRITICAL) - fix, or add an allowlist entry with a plan phase",
        [
            f"{f.ecosystem}:{f.package}=={f.version} {f.display_id} {f.severity.upper()}"
            for f in result.uncovered
        ],
    )
    problems(
        "EXPIRED allowlist entries (past review_by) - re-triage and re-date, or remove",
        [f"{e.label} [{e.phase}] review_by {e.review_by}" for e in result.expired],
    )
    problems(
        "Stale allowlist entries (matched nothing; warning only) - remove them",
        [f"{e.label} [{e.phase}]" for e in result.stale],
    )
    problems("Warnings", result.warnings)

    head = ["severity", "ecosystem", "package", "version", "advisory", "covered by"]
    body = [
        [
            f.severity.upper()
            + ("" if f.severity_note in ("OSV", "npm") else f" ({f.severity_note})"),
            f.ecosystem,
            f.package,
            f.version,
            f.display_id,
            f.covered_by or "-",
        ]
        for f in rows
    ]
    if markdown:
        out.append("<details><summary>All advisories</summary>\n")
        out.append("| " + " | ".join(head) + " |")
        out.append("|" + "---|" * len(head))
        out.extend("| " + " | ".join(r) + " |" for r in body)
        out.append("\n</details>")
    else:
        widths = [
            max(len(h), *(len(r[i]) for r in body)) if body else len(h)
            for i, h in enumerate(head)
        ]
        fmt = "  ".join("{:<%d}" % w for w in widths)
        out.append(fmt.format(*head))
        out.append(fmt.format(*("-" * w for w in widths)))
        out.extend(fmt.format(*r) for r in body)
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _load_json(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def cmd_python_input(args) -> int:
    try:
        lines = build_python_input(
            Path(args.constraints).read_text(encoding="utf-8"),
            Path(args.dockerfile).read_text(encoding="utf-8"),
        )
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    extra = [
        l for l in lines if l.split("==")[0] in ("torch", "torchvision", "setuptools")
    ]
    print(
        f"Wrote {len(lines)} pins to {args.out} (from the Dockerfile: {', '.join(extra)})"
    )
    return 0


def cmd_check(args) -> int:
    warnings: list[str] = []
    try:
        entries = load_allowlist(
            yaml.safe_load(Path(args.allowlist).read_text(encoding="utf-8"))
        )
        pip_data = _load_json(args.pip_json)
        findings = parse_pip_audit(pip_data)
        skipped = pip_audit_skips(pip_data)
        npm_findings, npm_warn = parse_npm_audit(
            _load_json(args.npm_json), _load_json(args.npm_lock)
        )
    except (ValueError, KeyError, OSError, json.JSONDecodeError, yaml.YAMLError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    findings += npm_findings
    warnings += npm_warn

    osv = OsvSeverity()
    assign_python_severity(findings, osv)
    if osv.down:
        warnings.append(
            "OSV unreachable (3 consecutive failures): remaining Python advisories counted as HIGH"
        )
    elif osv.errors:
        warnings.append(
            f"OSV lookup failed {osv.errors} time(s) after retry: those advisories counted as HIGH"
        )

    today = (
        dt.date.fromisoformat(args.today)
        if args.today
        else dt.datetime.now(dt.timezone.utc).date()
    )
    result = evaluate(findings, entries, today, warnings)
    print(render(result, markdown=False))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(render(result, markdown=True))
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps([f.__dict__ for f in findings], indent=1), encoding="utf-8"
        )
    for f in result.uncovered:
        print(
            f"::error title=Uncovered {f.severity.upper()} advisory::{f.ecosystem}:{f.package}=={f.version} {f.display_id}"
        )
    for e in result.expired:
        print(
            f"::error title=Expired allowlist entry::{e.label} [{e.phase}] review_by {e.review_by}"
        )
    for e in result.stale:
        print(f"::warning title=Stale allowlist entry::{e.label} matched nothing")
    # A package pip-audit could not audit is an unknown, not a pass (fail closed).
    for s in skipped:
        print(f"::error title=Package not audited::pip-audit skipped {s}")
    return 0 if result.ok and not skipped else 1


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("python-input")
    a.add_argument("--constraints", default="backend/constraints.txt")
    a.add_argument("--dockerfile", default="backend/Dockerfile")
    a.add_argument("--out", required=True)
    a.set_defaults(fn=cmd_python_input)
    c = sub.add_parser("check")
    c.add_argument("--pip-json", required=True)
    c.add_argument("--npm-json", required=True)
    c.add_argument("--npm-lock", default="package-lock.json")
    c.add_argument("--allowlist", default=".github/vuln-allowlist.yml")
    c.add_argument("--today", help="YYYY-MM-DD (tests only; default: today)")
    c.add_argument("--json-out", help="also write every finding as JSON")
    c.set_defaults(fn=cmd_check)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
