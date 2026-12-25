#!/bin/zsh
# See docs/deskhand.md. OUT_DIR [APPLE_DEVELOPMENT_IDENTITY [FIRST_DR]]
set -eu
umask 022
src=${0:A:h}
out=${1:?usage: build.sh OUT_DIR}
(( $# <= 3 )) || exit 2
identity=-
if (( $# >= 2 )); then
  [[ $2 == "Apple Development: "?* ]] || { echo "expected full Apple Development identity" >&2; exit 2 }
  identity=$2
fi
out=${out:a}
app=$out/Deskhand.app
[[ -e $app || -L $app ]] && { echo "refusing: $app exists" >&2; exit 2 }
mkdir -p $app/Contents/MacOS
cp $src/Info.plist $app/Contents/Info.plist
swiftc -O -swift-version 5 -o $app/Contents/MacOS/Deskhand $src/Deskhand.swift \
  -framework AppKit -framework ApplicationServices -framework CoreGraphics
/usr/bin/codesign --force --sign "$identity" --identifier local.synthetics.deskhand4 $app
if (( $# == 1 )); then
  /usr/bin/codesign --verify --strict $app
else
  /usr/bin/python3 -I $src/check_dr.py $app "${@:3}"
fi
$app/Contents/MacOS/Deskhand --selftest </dev/null
shasum -a 256 $app/Contents/MacOS/Deskhand
