#!/usr/bin/env python3
"""Bake the embedding model into the image at BUILD time (B3).

Run by the Dockerfile as `python scripts/download_models.py` (it puts the
backend on sys.path itself), as root, with SENTENCE_TRANSFORMERS_HOME pointing
at /opt/tru8-models, which the app user can then only read.
Downloads exactly the pinned revision (app/core/ml_models.py) and exits
non-zero if it cannot: a failed download fails the BUILD, so Railway keeps
the previous deploy live. (It used to run on every boot, never found its own
cache, and on a Hugging Face outage exited 0 and left the model to load lazily
on the first check: issues log #27.)

The Dockerfile then sets HF_HUB_OFFLINE=1 and loads the model again, so the
build also proves the baked copy loads with no network.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.ml_models import EMBEDDING_MODEL, EMBEDDING_MODEL_REVISION  # noqa: E402

ATTEMPTS = 3


def main() -> int:
    cache = os.environ.get("SENTENCE_TRANSFORMERS_HOME", "(default)")
    print(
        f"Baking {EMBEDDING_MODEL}@{EMBEDDING_MODEL_REVISION} into {cache}", flush=True
    )
    from sentence_transformers import SentenceTransformer

    for attempt in range(1, ATTEMPTS + 1):
        try:
            model = SentenceTransformer(
                EMBEDDING_MODEL, revision=EMBEDDING_MODEL_REVISION
            )
            dim = model.get_sentence_embedding_dimension()
            print(f"Model baked: dimension {dim}", flush=True)
            return 0
        except Exception as exc:  # noqa: BLE001 — report and retry
            print(f"  attempt {attempt}/{ATTEMPTS} failed: {exc}", flush=True)
            if attempt < ATTEMPTS:
                time.sleep(15 * attempt)
    print(
        "ERROR: could not download the embedding model; failing the build.", flush=True
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
