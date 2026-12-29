#!/usr/bin/env bash
# Build seL4 x86_64 with the Rust root server.
# Delegates to scripts/build-baremetal.sh (pinned seL4 + rust-sel4 + GRUB ISO).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$SCRIPT_DIR/build-baremetal.sh" "$@"
