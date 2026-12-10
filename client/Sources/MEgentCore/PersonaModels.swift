import Foundation

public struct Persona: Equatable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let about: String
    public let position: Int
    public let shareWork: Bool
    public let isMe: Bool
    public let first: Bool
    public let memoryCount: Int
    public let habitCount: Int

    public init(
        id: String,
        name: String,
        about: String,
        position: Int,
        shareWork: Bool,
        isMe: Bool,
        first: Bool,
        memoryCount: Int,
        habitCount: Int
    ) {
        self.id = id
        self.name = name
        self.about = about
        self.position = position
        self.shareWork = shareWork
        self.isMe = isMe
        self.first = first
        self.memoryCount = memoryCount
        self.habitCount = habitCount
    }

    public init?(_ json: JSONValue) {
        guard let id = json["id"]?.stringValue,
              let name = json["name"]?.stringValue,
              let about = json["about"]?.stringValue,
              let position = json["position"]?.intValue,
              let shareWork = json["share_work"]?.boolValue,
              let isMe = json["is_me"]?.boolValue,
              let first = json["first"]?.boolValue,
              let counts = json["counts"],
              let memoryCount = counts["memory"]?.intValue,
              let habitCount = counts["habits"]?.intValue else { return nil }
        self.id = id
        self.name = name
        self.about = about
        self.position = position
        self.shareWork = shareWork
        self.isMe = isMe
        self.first = first
        self.memoryCount = memoryCount
        self.habitCount = habitCount
    }
}
