import Foundation
import Testing

@Test func bothClientLanguagesHaveTheSameKeys() throws {
    let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
        .appendingPathComponent("../../Sources/MEgentClient/Resources").standardizedFileURL
    func strings(_ lang: String) throws -> [String: String] {
        let url = root.appendingPathComponent("\(lang).lproj/Localizable.strings")
        let data = try Data(contentsOf: url)
        return try #require(PropertyListSerialization.propertyList(from: data, format: nil) as? [String: String])
    }
    let zh = try strings("zh-Hans")
    let en = try strings("en")
    #expect(Set(zh.keys) == Set(en.keys))
    for key in ["home.copy_me", "home.my_profile", "home.import_prompt.title", "home.import_prompt.go",
                "home.import_prompt.dismiss", "settings.imports", "settings.imports_desc", "copyme.banner", "copyme.end",
                "import.title", "import.selected", "import.mine", "import.drawer", "import.drawer.work",
                "import.drawer.personal", "import.names", "import.more", "import.excludes", "import.files",
                "import.estimate", "import.total", "import.start", "import.findings", "chat.open_file",
                "chat.drop_hint", "settings.price_in", "settings.price_out", "settings.currency",
                "settings.category.folders", "settings.folders.add", "settings.folders.denied",
                "settings.folders.hint", "ledger.page.title", "letgo.page.title",
                "settings.connectors.title", "settings.weekly.title", "card.view_full",
                "copyme.page.title", "copyme.default_suffix", "copyme.new_persona",
                "copyme.share", "copyme.rank", "copyme.counts", "copyme.import_them",
                "copyme.import_me", "copyme.start_btn", "copyme.end_btn",
                "persona.rename", "persona.move_up", "persona.move_down",
                "persona.delete", "persona.delete_confirm", "persona.name",
                "persona.about", "persona.save", "persona.err.bad_name",
                "persona.err.duplicate", "persona.err.bad_about",
                "persona.picker", "import.persona",
                "task.page.thinking_off", "task.page.effort_low", "task.page.effort_high",
                "task.page.memory_off", "task.page.memory_on",
                "composer.thinking.pill", "composer.thinking.on", "composer.thinking.off",
                "composer.thinking.cannot_disable", "composer.thinking.forced_on_tip",
                "composer.effort.pill", "composer.effort.low", "composer.effort.medium", "composer.effort.high",
                "composer.effort.unsupported_tip", "composer.effort.thinking_off_tip",
                "composer.caps.checking",
                "composer.memory.pill", "composer.memory.auto", "composer.memory.auto_desc",
                "composer.memory.on", "composer.memory.on_desc",
                "composer.memory.off", "composer.memory.off_desc",
                "composer.summary.thinking", "composer.summary.memory", "composer.panel.open",
                "composer.panel.model", "composer.panel.thinking", "composer.panel.memory",
                "composer.panel.footer", "composer.model.default", "composer.model.default_plain",
                "composer.model.add_hint", "settings.common_models", "settings.common_models_hint",
                "settings.bg.glass", "settings.bg.glass_detail", "settings.bg.glass_color",
                "settings.bg.glass_color_detail"] {
        #expect(zh[key]?.isEmpty == false)
        #expect(en[key]?.isEmpty == false)
    }
}
