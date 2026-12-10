#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
swift build -c release --product MEgentClient "$@"
APP="MEgent.app"
rm -rf "$APP"; mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp .build/release/MEgentClient "$APP/Contents/MacOS/MEgent"
cp -R .build/release/MEgentClient_MEgentClient.bundle "$APP/Contents/Resources/"
cp .build/release/MEgentClient_MEgentClient.bundle/Contents/Resources/AppIcon.icns "$APP/Contents/Resources/"
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleIdentifier</key><string>com.megent.client</string>
  <key>CFBundleName</key><string>MEgent</string>
  <key>CFBundleExecutable</key><string>MEgent</string>
  <key>CFBundleIconFile</key><string>AppIcon.icns</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1.1</string>
  <key>CFBundleVersion</key><string>2</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>CFBundleDevelopmentRegion</key><string>zh-Hans</string>
  <key>CFBundleLocalizations</key><array><string>zh-Hans</string><string>en</string></array>
</dict></plist>
PLIST
codesign --force --options runtime --timestamp=none -s "MEgent Local Signing" "$APP"
codesign --verify --strict "$APP"
codesign -d -r- "$APP" 2>&1 | sed -n 's/^designated => //p'
