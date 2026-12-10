import Foundation

public struct RPCError: Error, Sendable, Equatable, Codable {
    public let code: Int
    public let message: String
    public let data: JSONValue?
    public init(code: Int, message: String, data: JSONValue? = nil) {
        self.code = code
        self.message = message
        self.data = data
    }
}

public struct RPCNotification: Sendable, Equatable {
    public let method: String
    public let params: [String: JSONValue]
    public init(method: String, params: [String: JSONValue]) { self.method = method; self.params = params }
}

public enum RPCMessageError: Error, Sendable, Equatable {
    case notAMessage
}

public enum RPCMessage: Sendable, Equatable {
    case response(id: Int, result: JSONValue?, error: RPCError?)
    case notification(RPCNotification)

    private struct Raw: Decodable {
        let id: Int?
        let result: JSONValue?
        let error: RPCError?
        let method: String?
        let params: [String: JSONValue]?
    }

    private struct Request: Encodable {
        let jsonrpc = "2.0"
        let id: Int
        let method: String
        let params: [String: JSONValue]
    }

    public static func decode(_ line: Data) throws -> RPCMessage {
        let raw = try JSONDecoder().decode(Raw.self, from: line)
        if let id = raw.id {
            return .response(id: id, result: raw.result, error: raw.error)
        }
        if let method = raw.method {
            return .notification(RPCNotification(method: method, params: raw.params ?? [:]))
        }
        throw RPCMessageError.notAMessage
    }

    public static func encodeRequest(id: Int, method: String, params: [String: JSONValue]) throws -> Data {
        var data = try JSONEncoder().encode(Request(id: id, method: method, params: params))
        data.append(0x0A)
        return data
    }
}
