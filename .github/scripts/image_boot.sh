#!/usr/bin/env bash
# Boot the backend image and judge its startup log (images.yml, P0.4).
#
#   image_boot.sh boot <name>
#       Run $IMAGE as container <name> through its own ENTRYPOINT (host network,
#       env from $RUNNER_TEMP/api.env, model cache volume tru8-models) and wait
#       up to 300 s — Railway's healthcheckTimeout — for /api/v1/health/ to
#       answer 200 with status=healthy, environment=production.
#
#   image_boot.sh assert-logs <name> [--must STR]... [--must-not STR]...
#       Check the container's log. The failure strings below are ALWAYS
#       forbidden; each is a literal the code prints (verified 2026-12-02):
#         "Migration failed"                      entrypoint.sh (production abort)
#         "Base table setup failed"               entrypoint.sh (swallowed: || echo)
#         "No sentence-transformers model found"  sentence_transformers 2.3.1 (B3: the
#                                                 baked model is missing or unreadable;
#                                                 it then builds a plain mean-pooling
#                                                 model with no Normalize, silently)
#         "Embedding model warmup failed"         main.py warmup_ml_models (swallowed)
#         "Failed to initialize embedding service" app/services/embeddings.py
#         "Embedding generation failed"           app/services/embeddings.py (returns zeros)
#       All but the first are swallowed by the code and would still reach a
#       healthy /health — which is exactly why the log is read.
set -euo pipefail

: "${IMAGE:?}" "${LOGS:?}"
mkdir -p "$LOGS"

FORBIDDEN=(
  "Migration failed"
  "Base table setup failed"
  "No sentence-transformers model found"
  "Embedding model warmup failed"
  "Failed to initialize embedding service"
  "Embedding generation failed"
)

boot() {
  local name=$1
  docker run -d --name "$name" --network host \
    --env-file "$RUNNER_TEMP/api.env" \
    -v tru8-models:/app/models \
    "$IMAGE" > /dev/null
  local started=$SECONDS body
  while (( SECONDS - started < 300 )); do
    if body=$(curl -fsS --max-time 5 http://localhost:8000/api/v1/health/ 2>/dev/null); then
      echo "health after $((SECONDS - started)) s: $body"
      echo "$body" | jq -e '.status == "healthy" and .environment == "production"' > /dev/null \
        || { echo "::error::unexpected health payload"; exit 1; }
      return 0
    fi
    if [ "$(docker inspect -f '{{.State.Running}}' "$name")" != true ]; then
      echo "::error::$name exited before becoming healthy"
      docker logs "$name" 2>&1 | tail -100
      exit 1
    fi
    sleep 5
  done
  echo "::error::$name not healthy within 300 s"
  docker logs "$name" 2>&1 | tail -100
  exit 1
}

assert_logs() {
  local name=$1; shift
  local log="$LOGS/$name.log" fails=0 s
  docker logs "$name" > "$log" 2>&1
  local -a must=() must_not=("${FORBIDDEN[@]}")
  while (( $# )); do
    case "$1" in
      --must) must+=("$2"); shift 2 ;;
      --must-not) must_not+=("$2"); shift 2 ;;
      *) echo "unknown arg $1"; exit 2 ;;
    esac
  done
  for s in "${must[@]}"; do
    if grep -qF -- "$s" "$log"; then echo "PASS log contains: $s"
    else echo "::error::FAIL log lacks: $s"; fails=$((fails + 1)); fi
  done
  for s in "${must_not[@]}"; do
    if grep -qF -- "$s" "$log"; then
      echo "::error::FAIL log contains: $s"; grep -nF -- "$s" "$log" | head -5
      fails=$((fails + 1))
    else echo "PASS log free of: $s"; fi
  done
  # Informational: tracebacks that did not stop boot.
  echo "tracebacks in log: $(grep -c '^Traceback' "$log" || true)"
  (( fails == 0 ))
}

case "${1:-}" in
  boot) boot "$2" ;;
  assert-logs) shift; assert_logs "$@" ;;
  *) echo "usage: $0 boot <name> | assert-logs <name> [--must S] [--must-not S]"; exit 2 ;;
esac
