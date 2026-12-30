#!/bin/zsh
# See docs/deskhand.md. OUT_DIR [DEVELOPER_ID_APPLICATION_IDENTITY [FIRST_DR]]
set -eu
umask 022
src=${0:A:h}
out=${1:?usage: build.sh OUT_DIR}
(( $# <= 3 )) || exit 2
identity=-
if (( $# >= 2 )); then
  /usr/bin/python3 -I $src/check_dr.py "$2"
  identity=$2
fi
out=${out:a}
app="$out/Deskhand 4.app"
[[ -e $app || -L $app ]] && { echo "refusing: $app exists" >&2; exit 2 }
mkdir -p $app/Contents/MacOS
cp $src/Info.plist $app/Contents/Info.plist
# OUT SOURCE [FLAG...]: one program for macOS 14 and later, Apple silicon and Intel, as in release.py
compile() {
  local made=$1 arch parts=()
  for arch in arm64 x86_64; do
    swiftc -O -swift-version 5 -target $arch-apple-macos14.0 -o $made-$arch "${@:2}"
    parts+=$made-$arch
  done
  lipo -create $parts -output $made
  rm $parts
}
compile $app/Contents/MacOS/Deskhand $src/Deskhand.swift -framework AppKit -framework ApplicationServices -framework CoreGraphics
child=$app/Contents/Helpers/AgendaViewer.app
mkdir -p $child/Contents/MacOS
cp $src/Viewer.plist $child/Contents/Info.plist
compile $child/Contents/MacOS/AgendaViewer $src/AgendaViewer.swift
/usr/bin/codesign --force --sign "$identity" --identifier local.synthetics.deskhand4.viewer $child
/usr/bin/codesign --verify --strict $child
/usr/bin/codesign --force --sign "$identity" --identifier local.synthetics.deskhand4 $app
if (( $# == 1 )); then
  /usr/bin/codesign --verify --strict $app
else
  /usr/bin/python3 -I $src/check_dr.py "$identity" $app "${@:3}"
fi
$app/Contents/MacOS/Deskhand --selftest </dev/null
shasum -a 256 $app/Contents/MacOS/Deskhand
