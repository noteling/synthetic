#!/bin/zsh
# Build Deskhand.app (slice B, docs/deskhand.md): compile, ad-hoc sign, run the self-test, print the binary's
# SHA-256 for deskhand.json. Usage: helpers/deskhand/build.sh OUT_DIR   (OUT_DIR must not contain Deskhand.app yet)
# A rebuild changes the code hash, so macOS asks for the Accessibility and Screen Recording grants again: rebuild only
# for a real defect, and record the new SHA-256 (ruling B3).
set -eu
umask 022
src=${0:A:h}
out=${1:?usage: build.sh OUT_DIR}
app=$out/Deskhand.app
[[ -e $app ]] && { echo "refusing: $app exists" >&2; exit 2 }
mkdir -p $app/Contents/MacOS
cp $src/Info.plist $app/Contents/Info.plist
swiftc -O -swift-version 5 -o $app/Contents/MacOS/Deskhand $src/Deskhand.swift \
  -framework AppKit -framework ApplicationServices -framework CoreGraphics
codesign --force --sign - --identifier local.synthetics.deskhand4 $app
codesign --verify --strict $app
$app/Contents/MacOS/Deskhand --selftest </dev/null
shasum -a 256 $app/Contents/MacOS/Deskhand
