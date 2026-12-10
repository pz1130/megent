from megent.hostrun.folders import describe_for_task, for_drawer, readable, validate


def item(p, drawer="work", access="read"):
    return {"path": str(p), "drawer": drawer, "access": access}


def keys(problems):
    return [x["key"] for x in problems]


def test_ok_and_too_broad(home, tmp_path_factory):
    base = tmp_path_factory.mktemp("u")
    a = base / "a"
    a.mkdir()
    assert validate([item(a)], home, base) == []
    assert keys(validate([item("/")], home, base)) == ["folders.err.too_broad"]
    assert keys(validate([item(base)], home, base)) == ["folders.err.too_broad"]


def test_forbidden_places(home, tmp_path_factory):
    user = tmp_path_factory.mktemp("u")
    (user / ".ssh").mkdir(parents=True)
    (user / "Library" / "Mail").mkdir(parents=True)
    assert keys(validate([item(user / ".ssh")], home, user)) == ["folders.err.forbidden"]
    assert keys(validate([item(user / "Library")], home, user)) == ["folders.err.forbidden"]
    assert keys(validate([item(home.home)], home, user)) == ["folders.err.forbidden"]
    assert keys(validate([item(home.home.parent)], home, user)) == ["folders.err.forbidden"]


def test_nested_folders_in_different_drawers_refused(home, tmp_path_factory):
    base = tmp_path_factory.mktemp("u")
    parent = base / "docs"
    child = parent / "私人"
    child.mkdir(parents=True)
    assert keys(validate([item(parent, "work"), item(child, "personal")], home, base)) == [
        "folders.err.nested_drawers"
    ]
    assert validate([item(parent, "work"), item(child, "work", "write")], home, base) == []


def test_not_dir_and_too_many(home, tmp_path_factory):
    base = tmp_path_factory.mktemp("u")
    f = base / "f.txt"
    f.write_text("x")
    assert keys(validate([item(f)], home, base)) == ["folders.err.not_dir"]
    many = []
    for i in range(31):
        d = base / f"d{i}"
        d.mkdir()
        many.append(item(d))
    assert "folders.err.too_many" in keys(validate(many, home, base))


def test_for_drawer_and_note(settings, tmp_path_factory):
    base = tmp_path_factory.mktemp("f")
    w, p = base / "w", base / "p"
    w.mkdir()
    p.mkdir()
    settings.set("files.folders", [item(w, "work", "write"), item(p, "personal")])
    assert [f.path for f in for_drawer(settings, "work")] == [w.resolve()]
    note = describe_for_task(settings, "work")
    assert str(w.resolve()) in note and "可改" in note and str(p) not in note
    assert describe_for_task(settings, "personal") is not None
    settings.set("files.folders", [])
    assert describe_for_task(settings, "work") is None


def test_readable(tmp_path):
    assert readable(tmp_path) is None
    assert readable(tmp_path / "nope") == "missing"
