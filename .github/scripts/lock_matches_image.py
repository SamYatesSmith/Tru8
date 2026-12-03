#!/usr/bin/env python3
"""Fail unless backend/constraints.txt is exactly what the built image ships (B3).

usage: lock_matches_image.py <constraints.txt> <pip-freeze.txt> [<Dockerfile>]

The lock must pin every package in the image's `pip freeze`, at the same
version, and must pin nothing the image does not carry. torch and setuptools
are installed by the Dockerfile outside the lock, so they are checked against
the Dockerfile's own pins instead. Before B3 the lock carried 51 entries for
packages nothing used (audit/2026-12-03_b3_dead_weight_design.md); this keeps
it honest in both directions.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

DOCKERFILE_PINNED = ("torch", "setuptools")
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)$")
_DOCKER_PIN = re.compile(r"(?<![\w.-])(torch|setuptools)==([0-9][^\s\\;#]*)")


def canon(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_pins(text: str, what: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith(("-e", "--editable")):
            # An editable install cannot be pinned by version: fail closed.
            raise ValueError(f"{what}: editable install: {raw.strip()!r}")
        if line.startswith("-"):
            continue
        m = _PIN.match(line.split(";", 1)[0].strip())
        if not m:
            raise ValueError(f"{what}: not a name==version pin: {raw.strip()!r}")
        pins[canon(m.group(1))] = m.group(2)
    return pins


def dockerfile_pins(text: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    for m in _DOCKER_PIN.finditer(text):
        prev = pins.get(m.group(1))
        if prev and prev != m.group(2):
            raise ValueError(
                f"Dockerfile pins {m.group(1)} twice ({prev}, {m.group(2)})"
            )
        pins[m.group(1)] = m.group(2)
    return pins


def compare(
    lock: dict[str, str], image: dict[str, str], docker: dict[str, str]
) -> list[str]:
    problems = []
    for name in DOCKERFILE_PINNED:
        want, got = docker.get(name), image.get(name)
        if want is None:
            problems.append(f"Dockerfile does not pin {name}")
        elif got != want:
            problems.append(f"{name}: Dockerfile pins {want}, image has {got}")
        if name in lock:
            problems.append(
                f"{name} is pinned in the Dockerfile; remove it from the lock"
            )
    shipped = {n: v for n, v in image.items() if n not in DOCKERFILE_PINNED}
    for name in sorted(shipped.keys() - lock.keys()):
        problems.append(f"in the image but not in the lock: {name}=={shipped[name]}")
    for name in sorted(lock.keys() - shipped.keys()):
        problems.append(f"in the lock but not in the image: {name}=={lock[name]}")
    for name in sorted(lock.keys() & shipped.keys()):
        if lock[name] != shipped[name]:
            problems.append(
                f"{name}: lock pins {lock[name]}, image has {shipped[name]}"
            )
    return problems


def main(argv: list[str]) -> int:
    if len(argv) not in (2, 3):
        print(__doc__)
        return 2
    constraints, freeze = Path(argv[0]), Path(argv[1])
    dockerfile = Path(argv[2]) if len(argv) == 3 else constraints.parent / "Dockerfile"
    lock = parse_pins(constraints.read_text(encoding="utf-8"), str(constraints))
    image = parse_pins(freeze.read_text(encoding="utf-8"), str(freeze))
    docker = dockerfile_pins(dockerfile.read_text(encoding="utf-8"))
    problems = compare(lock, image, docker)
    for p in problems:
        print(f"::error::{p}")
    print(
        f"lock {len(lock)} pins, image {len(image)} packages "
        f"({', '.join(f'{n}=={image.get(n)}' for n in DOCKERFILE_PINNED)} from the Dockerfile): "
        + ("MISMATCH" if problems else "exact match")
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
