import Testing
@testable import MEgentCore

// Task 31 审阅：设置页每次重读都会把输入框整份换掉，没保存的改动、保存 key 失败的提示都没了

@Test func untouchedDraftFollowsTheServer() {
    var d = Draft("a")
    d.refresh("b")
    #expect(d.value == "b" && !d.isEdited)
}

@Test func editedDraftIsKeptAcrossRefreshes() {
    var d = Draft("a")
    d.value = "typed"                              // 用户改了、还没保存
    d.refresh("b")                                 // 别处存了设置、或推来 settings.changed
    #expect(d.value == "typed" && d.isEdited)
    d.refresh("c")
    #expect(d.value == "typed")
}

@Test func draftFollowsAgainOnceItMatchesWhatWasSaved() {
    var d = Draft("a")
    d.value = "b"                                  // 改成 b，存好了
    d.refresh("b")                                 // 重读回来的正是 b
    #expect(!d.isEdited)
    d.refresh("c")                                 // 之后别人改成 c：跟着变
    #expect(d.value == "c")
}

@Test func secretNameSuffixMatchesTheServerRule() {
    // 控制服务的 SECRET_NAME：model:/mail: 后面只能是 [a-z0-9_-]{1,32}
    #expect(isValidSecretSuffix("anthropic") && isValidSecretSuffix("qq_mail-2"))
    #expect(!isValidSecretSuffix("Work") && !isValidSecretSuffix("工作") && !isValidSecretSuffix(""))
    #expect(!isValidSecretSuffix(String(repeating: "a", count: 33)))
}
