"""Browser APIs, CSS pipeline, production build."""

import asyncio
import os

import pytest

import importlib as _il
# NOTE: ``pyweb.browser`` the module shares its name with the ``@browser``
# decorator (``from pyweb import browser``). importlib resolves via
# sys.modules so this is immune to the package-attr shadowing.
# Users should prefer ``from pyweb.browser import storage, ...``.
_b = _il.import_module("pyweb.browser")
from pyweb import build as _build
from pyweb import css as _css


def test_storage_server_stub_roundtrip():
    _b.storage["theme"] = "dark"
    assert _b.storage["theme"] == "dark"
    assert _b.storage.get("missing", "dflt") == "dflt"
    del _b.storage["theme"]
    assert _b.storage["theme"] is None


def test_sensor_apis_raise_on_server():
    for coro in (_b.clipboard.write("x"), _b.location.current(),
                 _b.camera.photo(), _b.notifications.send("t"),
                 _b.share.text("t", "x"), _b.filesystem.pick_text()):
        with pytest.raises(_b.BrowserUnavailable):
            asyncio.run(coro)
    with pytest.raises(_b.BrowserUnavailable):
        _b.location.watch(lambda p: None)


def test_graceful_defaults_on_server():
    assert asyncio.run(_b.fetch.get("https://x"))["status"] == 0
    assert asyncio.run(_b.permissions.query("camera")) == "denied"
    assert _b.vibrate.pulse() is False


def test_idb_server_falls_back_to_memory():
    async def go():
        await _b.idb.set("k", "v")
        assert await _b.idb.get("k") == "v"
        await _b.idb.delete("k")
        assert await _b.idb.get("k", "d") == "d"
    asyncio.run(go())


def test_bindings_cover_all_apis():
    names = _build.bindings() if hasattr(_build, "bindings") else _b.bindings()
    for expect in ("storage", "clipboard", "location", "notifications",
                   "camera", "fetch", "idb", "bluetooth", "filesystem"):
        assert expect in names, expect


def test_user_import_patterns():
    """`pyweb.browser` is the browser-API module (no decorator shadows it)."""
    import pyweb
    from pyweb.browser import storage
    assert storage is _b.storage
    assert pyweb.browser is _b and pyweb.browser_api is _b


def test_css_dict_px_and_unitless():
    cls, sheet = _css.css({"padding": 12, "border_radius": 8,
                           "opacity": 0.5, "z_index": 3})
    assert "padding:12px" in sheet and "border-radius:8px" in sheet
    assert "opacity:0.5" in sheet and "z-index:3" in sheet
    assert sheet.startswith(f".{cls}")


def test_tokens_vars_and_stylesheet():
    t = _css.Tokens(primary="#635bff", space_md="16px")
    assert t.var("primary") == "var(--primary)"
    assert t.primary == "#635bff"
    sheet = t.stylesheet()
    assert "--primary:#635bff" in sheet
    with pytest.raises(KeyError):
        t.var("nope")
    with pytest.raises(AttributeError):
        t.nope


def test_css_module_scoping_is_stable():
    src = ".btn { color: red; } .btn:hover { color: blue; } h1 { margin: 0; }"
    m1, scoped1 = _css.module(src)
    m2, scoped2 = _css.module(src)
    assert m1 == m2 and scoped1 == scoped2  # deterministic
    assert "h1" in scoped1 and ".btn_" in scoped1
    assert ".btn " not in scoped1  # original selector gone


def test_tailwind_markers():
    assert _css.is_tailwind(_css.tw("flex gap-4"))
    assert not _css.is_tailwind("flex gap-4")


def test_extract_styles_splits_blocks():
    html = "<head><style>.a{color:red}</style></head><body>x</body>"
    clean, css_text = _css.extract_styles(html)
    assert "<style>" not in clean and ".a{color:red}" in css_text


def test_minify_shrinks_and_keeps_semantics():
    js = "/* c */\nfunction f( a , b ) {\n  // add\n  return a + b;\n}\n"
    out = _build.minify_js(js)
    assert len(out) < len(js) and "return a+b;" in out


COUNTER = ("from pyweb import App\napp = App()\n@app.page('/')\ndef Home():\n    count = 0\n"
           "    def inc():\n        count += 1\n    <button onclick={inc}>Count: {count}</button>\n"
           "@app.page('/about')\ndef About():\n    <p>static</p>\n")


def test_build_writes_hashed_split_artifacts(tmp_path):
    from pyweb.compiler import compile_source
    compiled = compile_source(COUNTER)
    manifest = _build.build(compiled, str(tmp_path), source=COUNTER)
    page = manifest["pages"]["Home"]
    assert page["js"].startswith("Home.") and page["js"].endswith(".js")
    assert page["runtime"].startswith("runtime.") and page["runtime"] != "runtime.js"
    js = open(str(tmp_path / "static" / page["js"])).read()
    assert f'from"./{page["runtime"]}"' in js.replace(" ", "")   # page imports the hashed runtime
    assert os.path.exists(str(tmp_path / "static" / page["runtime"]))
    html = open(str(tmp_path / "server" / "Home.html")).read()
    assert f'/static/{page["js"]}' in html
    assert manifest["pages"]["About"]["js"] == ""                  # static page ships no JS
    assert "<script" not in open(str(tmp_path / "server" / "About.html")).read()
    assert os.path.exists(str(tmp_path / "Dockerfile"))
    assert open(str(tmp_path / "app.pyweb")).read() == COUNTER
    assert manifest["app"] == "app.pyweb" and manifest["runtime_gzip_bytes"] > 0


def test_minifier_never_touches_literals():
    js = ('const a = "Count: " + b; // c\nconst u = "https://x.y/z";\n'
          "const r = /a\\/b[/]c/g; const t = `x ${a + \"}\"} y`;\nreturn a\n+b;")
    out = _build.minify_js(js)
    for lit in ['"Count: "', '"https://x.y/z"', "/a\\/b[/]c/g", '`x ${a + "}"} y`']:
        assert lit in out, lit
    assert "// c" not in out


def test_minifier_keeps_the_space_between_a_number_and_a_method():
    assert "5 .toFixed(1)" in _build.minify_js("const c = 5 .toFixed(1);")       # `5.toFixed(1)` is a syntax error
    assert _build.minify_js("const d = a .b;") == "const d=a.b;\n"               # only numbers need it


#: Each module's default export must be the same before and after minifying (run in Node).
MINIFY_CASES = [
    "const a = 1, b = {x: 2};\nconst s = `v=${ a + `in ${ b.x + `deep ${ a }` } out` } end`;\nexport default s;",
    "const f = (o) => `{${ o['}'] }}` ;\nexport default f({'}': 5});",
    "const s = `${ JSON.stringify({ a: { b: `x${ 1 + 1 }` } }) }`;\nexport default s;",
    "const t = 'a/b/c';\nlet r = 0;\nif (t.length > 2) /b\\/c/.test(t) && (r = 1);\nexport default r;",
    "const r = /[/'\"]+/g;\nexport default 'a/\\'b\"c'.replace(r, '-');",
    "const a = 8, g = 2, i = 1;\nconst x = a / g / i;\nconst y = (a) / 2;\nexport default [x, y];",
    "function f(s) {\n  return /^\\s*\\/\\/ x/.test(s);\n}\nexport default [f('  // x'), f('y')];",
    "const s = 'http://x.y/z'; // real comment\nconst t = \"/* not a comment */\";\nexport default [s, t];",
    "const s = `a // b\n /* c */ ${ 1 /* real */ + 1 } d`;\nexport default s;",
    "let a = 1\nlet b = a\n++b\nconst c = b\n;[1, 2].forEach((x) => { a += x })\nexport default [a, b, c]",
    "let a = 1, b = 2;\nconst c = a + +b;\nconst d = a - -b;\nconst e = a++ + b;\nexport default [c, d, e];",
    "const o = {in: 1};\nconst r = 'in' in o;\nfunction* g() { yield 1; yield* [2]; }\n"
    "export default [r, typeof o, [...g()], void 0 === undefined];",
    "const s = 'it\\'s \"q\" \\\\ // x';\nconst t = \"a\\\"b // c\";\nexport default [s, t];",
    "const h = (s, ...v) => s.raw.join('|') + v.join(',');\nexport default h`<a href=\"//x\">${ 1 }  </a>   ${ 2 }`;",
    "const s = `${ 'a/b'.replace(/\\//g, '}') }`;\nexport default s;",
    "const o = null;\nconst a = o?.x ?? 'd';\nconst b = o ?. [0] ?? (1 ? .5 : 2);\nexport default [a, b];",
    "const f = () => /a}b/;\nexport default f().source;",
    "let a = 3, b = 1;\nconst c = a-->b;\nexport default [a, c];",
    "const a = 2 ** 3 ** 2;\nconst b = 1..toString();\nconst c = 5 .toFixed(1);\nconst d = 1.5 .toFixed(0);\n"
    "export default [a, b, c, d];",
]


def test_minified_code_behaves_like_the_original(tmp_path):
    import json
    import shutil
    import subprocess

    import pytest
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    lines = ["const out = [];"]
    for i, src in enumerate(MINIFY_CASES):
        for kind, text in (("o", src), ("m", _build.minify_js(src))):
            (tmp_path / f"{kind}{i}.mjs").write_text(text)
        lines.append(f"out.push([(await import('./o{i}.mjs')).default, "
                     f"await import('./m{i}.mjs').then((m) => m.default, (e) => 'error: ' + e)]);")
    lines.append("console.log(JSON.stringify(out));")
    (tmp_path / "run.mjs").write_text("\n".join(lines))
    res = subprocess.run(["node", str(tmp_path / "run.mjs")], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    for src, (original, minified) in zip(MINIFY_CASES, json.loads(res.stdout)):
        assert original == minified, src


def test_content_hash_stable():
    assert _build.content_hash("x") == _build.content_hash("x")
    assert _build.content_hash("x") != _build.content_hash("y")
