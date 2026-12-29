import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parent.parent / "web" / "app.js"

# No JS toolchain in this repo: run the real helpers from app.js through a
# bare `node`, which GitHub's Ubuntu runners ship with. Skip without it.
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def _extract(source: str, name: str) -> str:
    # Top-level declarations in app.js end at the first line that is just
    # "}", "};" or "];" -- enough to lift one function or constant out.
    # One-line constants (const X = ...;) are matched first.
    match = re.search(rf"^const {name} = [^\n]*;$", source, re.M) or re.search(
        rf"^(?:function {name}\(|const {name} = ).*?^[}}\]];?$",
        source, re.S | re.M,
    )
    assert match, f"{name} not found in app.js"
    return match.group(0)


def _run(expr_by_name: dict[str, str]) -> dict:
    source = APP_JS.read_text()
    helpers = "\n".join(
        _extract(source, name) for name in ("HTML_ESCAPES", "escapeHtml", "safeUrl")
    )
    body = ",".join(f"{json.dumps(k)}: {v}" for k, v in expr_by_name.items())
    script = f"{helpers}\nconsole.log(JSON.stringify({{{body}}}));"
    out = subprocess.run(
        ["node", "-e", script], capture_output=True, text=True, timeout=30,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_escapes_both_quote_types_for_attributes():
    name = 'Movie" onmouseover="window.__xss=1" x=".mkv'
    result = _run({"name": f"escapeHtml({json.dumps(name)})"})

    escaped = result["name"]
    assert '"' not in escaped
    assert escaped == (
        "Movie&quot; onmouseover=&quot;window.__xss=1&quot; x=&quot;.mkv"
    )


def test_escapes_markup_and_single_quotes():
    result = _run({
        "tags": "escapeHtml(\"<img src=x onerror='a'>&\")",
        "nullish": "escapeHtml(null)",
        "number": "escapeHtml(5)",
    })

    assert result["tags"] == "&lt;img src=x onerror=&#39;a&#39;&gt;&amp;"
    assert result["nullish"] == ""
    assert result["number"] == "5"


def test_settings_value_with_quote_survives_round_trip():
    # A value="..." built from escapeHtml must decode back to the original,
    # not get cut off at the first quote.
    value = 'pa"ss\'word'
    result = _run({"v": f"escapeHtml({json.dumps(value)})"})

    decoded = (
        result["v"].replace("&quot;", '"').replace("&#39;", "'")
        .replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    )
    assert decoded == value


def test_release_links_only_allow_http():
    result = _run({
        "js": "safeUrl('javascript:alert(1)')",
        "data": "safeUrl('data:text/html,x')",
        "https": "safeUrl('https://github.com/x/releases/tag/v1')",
        "missing": "safeUrl(undefined)",
    })

    assert result == {
        "js": "#", "data": "#",
        "https": "https://github.com/x/releases/tag/v1", "missing": "#",
    }
