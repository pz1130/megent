# Open Computer Use input subset

Source: https://github.com/iFurySt/open-computer-use

Pinned commit: `79c552a5a7819bcd87474c6202414ef85152a6b9` (reviewed 2026-11-23).
License: MIT, Copyright (c) 2026 Leo; see [LICENSE](LICENSE).

The helper compiles a small, vendored native input subset as `OCUInput`.
It does not invoke the upstream autonomous agent, MCP server, auto-unlock,
virtual display, or private SkyLight input modes. No npm install or network
dependency is needed at build/runtime.

Upstream files in `packages/OpenComputerUseKit/Sources/OpenComputerUseKit/`:

| Original | SHA-256 | Local use |
| --- | --- | --- |
| `KeyMapping.swift` | `b7f1a574b1e7d5fe6e325d96e0840c101f63b7163c1cfb63de0028e9b1f66960` | Exact copy in `Sources/OCUInput/KeyMapping.swift` |
| `InputSimulation.swift` | `b292ca007e0ed9cb991166814f81ffcaa0d5b04ac318d55bc69e9406b50c784f` | Adapted into `Sources/OCUInput/Input.swift` |

Adaptations: injectable per-event emitter; lease/human checks at actual native
dispatch; releases prepared before presses and always cleaned up; correct
progressive double-click counts; raw pixel scrolling; no automatic activation
or fallback. Retains Unicode grapheme chunking, drag interpolation/deltas and
macOS 26+ drag gesture numbering. Uses global pointer input because MEgent's
judge requires an unobscured authorized window; keyboard events target the
currently focused PID and revalidate that PID before every press.

The best-effort AXManualAccessibility and AXEnhancedUserInterface setup in MEgentComputer/AX.swift also follows the pinned AccessibilitySnapshot.swift.

Window inventory, AX metadata, ScreenCaptureKit capture, file-panel handling,
FSEvents, power, local IPC and permission diagnostics are MEgent integration
code, not upstream OCU capabilities. Python retains policy and approvals.

When updating, review the upstream diff at a new explicit commit, verify source
hashes, refresh the license, port changes, and run both Swift and Python
computer tests. Never replace this subset with a floating `ocu mcp` command:
the unmodified MCP entry point lacks MEgent's event-time revocation guard.
