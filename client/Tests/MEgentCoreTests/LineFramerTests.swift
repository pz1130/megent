// client/Tests/MEgentCoreTests/LineFramerTests.swift
import Testing
import Foundation
@testable import MEgentCore

@Test func splitsMultipleAndPartialLines() throws {
    var f = LineFramer()
    #expect(try f.append(Data("{\"a\":1}\n{\"b\"".utf8)) == [Data("{\"a\":1}".utf8)])
    #expect(try f.append(Data(":2}\n".utf8)) == [Data("{\"b\":2}".utf8)])
}

@Test func keepsUTF8SplitAcrossChunks() throws {
    var f = LineFramer()
    let bytes = Array("中文\n".utf8)
    #expect(try f.append(Data(bytes[0..<2])) == [])
    #expect(try f.append(Data(bytes[2...])) == [Data("中文".utf8)])
}

@Test func rejectsOversizedLine() {
    var f = LineFramer()
    #expect(throws: FramerError.self) { _ = try f.append(Data(repeating: 0x61, count: LineFramer.maxLine + 1)) }
}
