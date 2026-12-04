#!/usr/bin/env bash
# Install the pinned diagnostic redactor the product image installs.
#
# The sandbox client redacts stdout and stderr through `rayloc redact` before
# diagnostics can be retained or exposed, and it fails closed when the
# executable is missing: diagnostic text comes back empty and marked
# unavailable. A test lane that never puts rayloc on PATH is therefore green
# without ever having read a sandbox stream, so the lane that asserts
# diagnostic text installs the same pin apps/api/Dockerfile installs: the same
# release, the same architecture, and the same digest.
#
# Usage: scripts/install-rayloc.sh [destination]   (default: /usr/local/bin/rayloc)
set -euo pipefail

RAYLOC_VERSION="2026.11.7"
RAYLOC_ASSET="rayloc-2026.11.7-x86_64-unknown-linux-musl.tar.gz"
RAYLOC_SHA256="31f83e7ad5809f24c5876973101dbb4899284c51844353b5f8283bcb9aaa7a76"

DESTINATION="${1:-/usr/local/bin/rayloc}"
ARCHIVE="$(umask 077 && mktemp "${TMPDIR:-/tmp}/rayloc-XXXXXX.tar.gz")"
EXTRACTED="$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/rayloc-XXXXXX")"
cleanup() { rm -f -- "$ARCHIVE"; rm -rf -- "$EXTRACTED"; }
trap cleanup EXIT

curl --fail --location --silent --show-error \
  "https://github.com/nhtua/rayloc/releases/download/v${RAYLOC_VERSION}/${RAYLOC_ASSET}" \
  --output "$ARCHIVE"
echo "${RAYLOC_SHA256}  ${ARCHIVE}" | sha256sum --check --status

tar -xzf "$ARCHIVE" -C "$EXTRACTED"
install -o root -g root -m 0755 \
  "${EXTRACTED%/}/${RAYLOC_ASSET%.tar.gz}/rayloc" "$DESTINATION"

rayloc --version | grep -Fx "rayloc ${RAYLOC_VERSION}"
