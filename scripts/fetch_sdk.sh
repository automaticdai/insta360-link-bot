#!/usr/bin/env bash
# Fetch Insta360's official Link SDK (not redistributed here: it ships no licence).
set -euo pipefail
SDK_REPO="https://github.com/Insta360Develop/Link-SDK.git"
SDK_COMMIT="${SDK_COMMIT:-2dd2c78186b0335a530042ae49accbef249d6a95}"
DEST="$(cd "$(dirname "$0")/.." && pwd)/third_party/Link-SDK"

if [ ! -d "$DEST/.git" ]; then
  git clone --filter=blob:none "$SDK_REPO" "$DEST"
fi
git -C "$DEST" fetch --quiet origin "$SDK_COMMIT"
git -C "$DEST" checkout --quiet "$SDK_COMMIT"
echo "Link SDK at $DEST ($(git -C "$DEST" rev-parse --short HEAD))"
