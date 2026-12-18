#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
for scheme in CRUCI-Free CRUCI-VoIP; do
  xcodebuild -project CRUCI.xcodeproj -scheme "$scheme" -sdk iphonesimulator \
    -destination 'generic/platform=iOS Simulator' \
    -derivedDataPath "${TMPDIR:-/tmp}/CRUCICheck/$scheme" CODE_SIGNING_ALLOWED=NO build
done
