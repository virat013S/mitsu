"""The browser opens the user's own search engine, not a hardcoded Bing."""
import json

from mitsu.browser import engines


def _write_prefs(root, brand_dir, template, name="Brave"):
    path = root / brand_dir / "Default" / "Preferences"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "default_search_provider_data": {
            "mirrored_template_url_data": {
                "short_name": name,
                "url": template,
                "keyword": ":test",
            }
        }
    }))
    return path


def test_reads_brave_search_from_preferences(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    engines._CACHE.clear()
    _write_prefs(tmp_path, "BraveSoftware/Brave-Browser",
                 "https://search.brave.com/search?q={searchTerms}")
    result = engines.default_engine("Brave", "/opt/brave-bin/brave")
    assert result["name"] == "Brave Search"
    assert result["home"] == "https://search.brave.com/"
    assert engines.search_url("hello world", result) == (
        "https://search.brave.com/search?q=hello+world")


def test_unknown_browser_falls_back_to_google(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    engines._CACHE.clear()
    result = engines.default_engine("Firefox", "/usr/bin/firefox")
    assert result["home"] == "https://www.google.com/"
    assert result["source"] == "fallback"


def test_new_tab_url_wins_when_the_engine_defines_one(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    engines._CACHE.clear()
    path = tmp_path / "BraveSoftware/Brave-Browser/Default/Preferences"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "default_search_provider_data": {
            "template_url_data": {
                "short_name": "Startpage",
                "url": "https://www.startpage.com/sp/search?query={searchTerms}",
                "new_tab_url": "https://www.startpage.com/",
            }
        }
    }))
    result = engines.default_engine("Brave")
    assert result["name"] == "Startpage"
    assert result["home"] == "https://www.startpage.com/"
