#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
if xcrun --find xctest >/dev/null 2>&1; then
  exec swift test --filter 'MEgentComputerCoreTests|OCUInputTests' "$@"
fi
# Command Line Tools can ship Testing.framework without the xctest launcher.
# Compile the same test cases into Swift Testing's executable runner. No native
# event is posted: the input emitter and drag gesture source are test doubles.
DEV_ROOT=$(xcode-select -p)
FRAMEWORKS="$DEV_ROOT/Library/Developer/Frameworks"
TESTING_PLUGIN="$DEV_ROOT/usr/lib/swift/host/plugins/testing/libTestingMacros.dylib"
INTEROP="$DEV_ROOT/Library/Developer/usr/lib"
OUT="$PWD/.build/computer-unit-tests"
mkdir -p "$OUT"
sed '/^@testable import /d' Tests/MEgentComputerCoreTests/GatesTests.swift > "$OUT/GatesTests.swift"
sed '/^@testable import /d' Tests/OCUInputTests/InputTests.swift > "$OUT/InputTests.swift"
cat > "$OUT/Runner.swift" <<'SWIFT'
import Testing
@main struct Runner {
    static func main() async { await Testing.__swiftPMEntryPoint() as Never }
}
SWIFT
swiftc -parse-as-library -module-cache-path "$OUT/cache" -module-name MEgentComputerNativeTests \
  -F "$FRAMEWORKS" -load-plugin-library "$TESTING_PLUGIN" \
  -Xlinker -rpath -Xlinker "$FRAMEWORKS" \
  Sources/OCUInput/Input.swift Sources/OCUInput/KeyMapping.swift Sources/MEgentComputerCore/*.swift \
  "$OUT/GatesTests.swift" "$OUT/InputTests.swift" "$OUT/Runner.swift" -o "$OUT/run"
DYLD_LIBRARY_PATH="$INTEROP${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}" "$OUT/run" "$@"
