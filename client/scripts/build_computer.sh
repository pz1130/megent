#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
# Match build_app.sh's stable signing identity so TCC can retain permissions.
swift build -c release --product MEgentComputer "$@"
BIN_DIR=$(swift build -c release --show-bin-path "$@")
APP="MEgentComputer.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$BIN_DIR/MEgentComputer" "$APP/Contents/MacOS/MEgentComputer"
cp Vendor/open-computer-use/LICENSE "$APP/Contents/Resources/OCU-LICENSE.txt"
cp Vendor/open-computer-use/README.md "$APP/Contents/Resources/OCU-PROVENANCE.md"
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>com.megent.computer</string>
  <key>CFBundleName</key><string>MEgentComputer</string>
  <key>CFBundleExecutable</key><string>MEgentComputer</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSUIElement</key><true/>
</dict></plist>
PLIST
codesign --force --options runtime --timestamp=none -s "${MEGENT_SIGNING_IDENTITY:-MEgent Local Signing}" "$APP"
codesign --verify --strict "$APP"
printf 'Built %s/%s\n' "$PWD" "$APP"
