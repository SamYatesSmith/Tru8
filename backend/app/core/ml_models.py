"""The one ML model the backend loads, pinned to an exact hub revision (B3).

Stdlib only: scripts/download_models.py imports this at image build time,
before the app's settings exist.

The revision is the commit of sentence-transformers/all-MiniLM-L6-v2 that
every production boot downloaded since 2026-06-01 (its last change), so
pinning it changes nothing that runs. The image bakes this revision in at
build time and runs with HF_HUB_OFFLINE=1, so production never fetches model
files or code from the hub. To move to a new revision: change it here, and the
next image build downloads and verifies it.
(audit/2026-12-03_b3_dead_weight_design.md)
"""

EMBEDDING_MODEL = "all-MiniLM-L6-v2"
EMBEDDING_MODEL_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
