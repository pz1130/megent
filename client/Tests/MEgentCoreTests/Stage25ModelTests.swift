// client/Tests/MEgentCoreTests/Stage25ModelTests.swift
import Foundation
import Testing
@testable import MEgentCore

@Test func folderItemDecodes() throws {
    let json = #"{"items":[{"path":"/Users/someone/Work","drawer":"work","access":"write","problem":"denied","python":"/opt/homebrew/bin/python3"}]}"#
    struct R: Codable { var items: [FolderItem] }
    let r = try JSONDecoder().decode(R.self, from: Data(json.utf8))
    #expect(r.items[0].drawer == "work")
    #expect(r.items[0].problem == "denied")
    #expect(r.items[0].id == "/Users/someone/Work")
    #expect(r.items[0].python == "/opt/homebrew/bin/python3")
}

@Test func apiVersionIsAtLeastFive() {
    #expect(clientAPIVersion >= 5)
}

@Test func clientStoreFoldersRoundTrip() async {
    let store = ClientStore { method, params in
        switch method {
        case "folders.list":
            return .object([
                "items": .array([
                    .object([
                        "path": .string("/Users/someone/Work"),
                        "drawer": .string("work"),
                        "access": .string("read"),
                        "problem": .null,
                        "python": .string("/usr/bin/python3"),
                    ]),
                ]),
            ])
        case "folders.set":
            let count = params["items"]?.arrayValue?.count ?? 0
            if count > 1 {
                return .object([
                    "ok": .bool(false),
                    "problems": .array([
                        .object(["key": .string("folders.err.nested_drawers"), "text": .string("nested conflict")]),
                    ]),
                ])
            }
            return .object(["ok": .bool(true)])
        case "folders.check":
            let path = params["path"]?.stringValue ?? ""
            return .object(["problem": path.contains("Docs") ? .string("denied") : .null])
        default:
            return .object([:])
        }
    }

    let listed = await store.folders()
    #expect(listed == [
        FolderItem(path: "/Users/someone/Work", drawer: "work", access: "read", problem: nil, python: "/usr/bin/python3"),
    ])
    #expect(await store.setFolders([listed[0]]).isEmpty)
    let problems = await store.setFolders([
        listed[0],
        FolderItem(path: "/Users/someone/Work/Sub", drawer: "personal", access: "read"),
    ])
    #expect(problems == [FolderProblem(key: "folders.err.nested_drawers", text: "nested conflict")])
    #expect(await store.checkFolder("/Users/someone/Docs") == "denied")
    #expect(await store.checkFolder("/Users/someone/Work") == nil)
}
