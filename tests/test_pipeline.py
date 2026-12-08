from mitsu.agents.pipeline import _files_from_answer


def test_file_map_is_read_from_a_fenced_json_answer():
    text = ('```json\n{"index.html": "<h1>Hi</h1>", '
            '"styles.css": "body{}", "app.js": "console.log(1)"}\n```')
    files = _files_from_answer(text)
    assert files["index.html"] == "<h1>Hi</h1>"
    assert files["styles.css"] == "body{}"


def test_file_map_rejects_escapes_and_prose():
    assert _files_from_answer("I made a page for you.") == {}
    assert _files_from_answer('{"../secret": "x", "ok.txt": "y"}') == {
        "ok.txt": "y"}
    assert _files_from_answer('{"a.txt": 3}') == {}
