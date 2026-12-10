import Foundation
import MEgentCore
import Testing

@Test func computerStatusAndAppParse() {
    let st = ComputerStatus([
        "enabled": .bool(true),
        "state": .string("takeover"),
        "task_id": .string("t1"),
        "task_title": .string("下账单"),
        "pending_card": .bool(true),
        "never": .array([.string("com.apple.Terminal"), .string("com.megent.client")]),
    ])
    #expect(st.enabled)
    #expect(st.state == "takeover")
    #expect(st.taskId == "t1")
    #expect(st.taskTitle == "下账单")
    #expect(st.pendingCard)
    #expect(st.never == ["com.apple.Terminal", "com.megent.client"])

    let app = ComputerApp(.object([
        "bundle_id": .string("com.microsoft.Excel"),
        "name": .string("Excel"),
        "drawers": .array([.string("work")]),
    ]))
    #expect(app?.bundleId == "com.microsoft.Excel")
    #expect(app?.drawers == ["work"])
    #expect(app?.toJSON().objectValue?["name"]?.stringValue == "Excel")

    let res = SetBrowserResult([
        "ok": .bool(false),
        "problems": .array([.string("missing policy")]),
    ])
    #expect(!res.ok)
    #expect(res.problems == ["missing policy"])
}

@Test func clientStoreStage4RoundTrips() async throws {
    let pngBytes = Data([0x89, 0x50, 0x4E, 0x47])
    let store = ClientStore(call: { method, params in
        switch method {
        case "computer.status":
            return .object([
                "enabled": .bool(true),
                "state": .string("held"),
                "task_id": .string("t1"),
                "task_title": .string("下账单"),
                "pending_card": .bool(false),
                "never": .array([.string("com.apple.Terminal")]),
            ])
        case "computer.enable":
            return .object(["ok": .bool(true), "enabled": params["on"] ?? .bool(false)])
        case "computer.set_browser":
            return .object(["ok": .bool(true)])
        case "computer.takeover":
            return .object(["key": .string("computer.taken_over")])
        case "computer.handback":
            return .object(["key": .string("computer.handed_back")])
        case "card.image":
            return .object(["png": .string(pngBytes.base64EncodedString())])
        case "computer.policy_commands":
            return .object(["commands": .array([.array([.string("defaults"), .string("write")])])])
        case "settings.set":
            return .object(["ok": .bool(true)])
        default:
            return .object([:])
        }
    })

    let st = await store.computerStatus()
    #expect(st?.state == "held")
    #expect(try await store.enableComputer(true) == true)
    let br = try await store.setBrowser("com.google.Chrome.beta")
    #expect(br.ok)
    #expect(await store.takeover(taskId: "t1") == "computer.taken_over")
    #expect(await store.handback(taskId: "t1") == "computer.handed_back")
    #expect(await store.cardImage(cardId: "c1") == pngBytes)
    #expect(await store.policyCommands() == [["defaults", "write"]])
    #expect(await store.setComputerApps([ComputerApp(bundleId: "a.b", name: "App", drawers: ["work"])]))
}

@Test func existingBrowserPickerAndModeRoundTrip() async throws {
    let store = ClientStore(call: { method, params in
        switch method {
        case "computer.set_browser_mode":
            #expect(params["mode"] == .string("existing"))
            return .object(["ok": .bool(true), "enabled": .bool(false)])
        case "computer.browser_windows":
            return .object([
                "windows": .array([.object(["id":.string("bw_a"),"title":.string("Signed in"),"bundle_id":.string("com.google.Chrome")])]),
                "shared": .object(["title":.string("Signed in"),"visible":.bool(false)])
            ])
        case "computer.share_browser":
            #expect(params["task_id"] == nil)
            #expect(params["selection_id"] == .string("bw_a"))
            return .object(["ok":.bool(true)])
        default: throw NSError(domain:"unexpected",code:1)
        }
    })
    #expect(try await store.setBrowserMode("existing") == false)
    let listing = try await store.browserWindows()
    #expect(listing.windows.first?.title == "Signed in")
    #expect(listing.shared == BrowserWindowShare(title: "Signed in", visible: false))
    try await store.shareBrowser(selectionId:"bw_a")
}
