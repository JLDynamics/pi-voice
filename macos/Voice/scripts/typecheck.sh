#!/usr/bin/env bash
# Compile all production source sets without signing, launching or replacing apps.
set -euo pipefail
cd "$(dirname "$0")/../../.."
export CLANG_MODULE_CACHE_PATH="${CLANG_MODULE_CACHE_PATH:-${TMPDIR:-/tmp}/chatbot-swift-cache}"
flags=(-typecheck -parse-as-library -target "$(uname -m)-apple-macos14.0")
sources=()
while IFS= read -r file; do
  sources+=("$file")
done < <(find macos/Voice/Sources -name '*.swift' | sort)
xcrun swiftc "${flags[@]}" -framework AppKit -framework AVFoundation -framework Carbon "${sources[@]}"
xcrun swiftc "${flags[@]}" pi-voice/setup/*.swift
xcrun swiftc "${flags[@]}" pi-voice/recorder/*.swift
