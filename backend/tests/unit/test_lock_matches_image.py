"""The CI check that the lock is exactly what the image ships (B3).

.github/scripts/lock_matches_image.py lives outside backend/, so it is
imported by path (as test_vuln_audit does).
"""

import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / ".github" / "scripts" / "lock_matches_image.py"
DOCKER = {"torch": "2.5.1+cpu", "setuptools": "84.2.1"}
IMAGE_TOOLS = {"torch": "2.5.1+cpu", "setuptools": "84.2.1"}


@pytest.fixture(scope="module")
def lm():
    spec = importlib.util.spec_from_file_location("lock_matches_image", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_exact_match_passes(lm):
    lock = {"fastapi": "0.115.6", "pillow": "13.0.0"}
    assert lm.compare(lock, {**lock, **IMAGE_TOOLS}, DOCKER) == []


def test_orphaned_lock_pin_fails(lm):
    """The pre-B3 state: the lock pinned packages the image no longer had."""
    lock = {"fastapi": "0.115.6", "spacy": "3.8.16"}
    problems = lm.compare(lock, {"fastapi": "0.115.6", **IMAGE_TOOLS}, DOCKER)
    assert problems == ["in the lock but not in the image: spacy==3.8.16"]


def test_unlocked_package_in_the_image_fails(lm):
    lock = {"fastapi": "0.115.6"}
    image = {"fastapi": "0.115.6", "websockets": "17.2", **IMAGE_TOOLS}
    assert lm.compare(lock, image, DOCKER) == [
        "in the image but not in the lock: websockets==17.2"
    ]


def test_version_drift_fails(lm):
    problems = lm.compare(
        {"pillow": "13.0.0"}, {"pillow": "12.0.0", **IMAGE_TOOLS}, DOCKER
    )
    assert problems == ["pillow: lock pins 13.0.0, image has 12.0.0"]


def test_dockerfile_pins_are_checked_by_version(lm):
    image = {"torch": "2.5.1+cpu", "setuptools": "78.1.0"}
    assert lm.compare({}, image, DOCKER) == [
        "setuptools: Dockerfile pins 84.2.1, image has 78.1.0"
    ]


def test_names_are_canonicalised(lm):
    lock = lm.parse_pins("PyYAML==6.0.3\nmarkdown_it_py==4.2.0\n", "lock")
    image = lm.parse_pins("pyyaml==6.0.3\nmarkdown-it-py==4.2.0\n", "freeze")
    assert lm.compare(lock, {**image, **IMAGE_TOOLS}, DOCKER) == []


def test_a_direct_reference_in_the_freeze_is_refused(lm):
    with pytest.raises(ValueError, match="not a name==version pin"):
        lm.parse_pins("en-core-web-sm @ file:///tmp/x.whl\n", "freeze")


def test_an_editable_install_in_the_freeze_is_refused(lm):
    with pytest.raises(ValueError, match="editable install"):
        lm.parse_pins("-e git+https://example.invalid/x.git#egg=x\n", "freeze")


def test_a_dockerfile_pinning_twice_is_refused(lm):
    with pytest.raises(ValueError, match="pins torch twice"):
        lm.dockerfile_pins("torch==2.5.1+cpu\ntorch==2.6.0+cpu\n")


def test_the_real_lock_and_dockerfile_parse(lm):
    lock = lm.parse_pins(
        (REPO / "backend" / "constraints.txt").read_text(encoding="utf-8"), "lock"
    )
    assert "fastapi" in lock and "torch" not in lock and "setuptools" not in lock
    text = (REPO / "backend" / "Dockerfile").read_text(encoding="utf-8")
    assert lm.dockerfile_pins(text) == {"torch": "2.5.1+cpu", "setuptools": "84.2.1"}
