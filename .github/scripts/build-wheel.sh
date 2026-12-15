#!/bin/bash
# Builds the Python wheel into dist/ (or the directory given as the first argument).
# Not called by the release workflow while GitHub releases carry no wheel. Use it to restore the
# wheel asset in .releaserc.yml or to build the wheel for a registry image.
set -e

OUT_DIR="${1:-dist}"

echo "info: Building Python wheel in ${OUT_DIR}..."
uv build --wheel --out-dir "${OUT_DIR}"
