"""Compiler: reactivity, RPC, SSR, placement and the secret boundary."""

from pathlib import Path

from pyweb.compiler import compile_source
from pyweb.runtime.server import Request, Server

COUNTER = Path("examples/counter/app.pyweb").read_text()
TODO = Path("examples/todo/app.pyweb").read_text()


def test_counter_reactive_count():
    out = compile_source(COUNTER, filename="app.pyweb")
    page = out["pages"]["Home"]
    assert page["signals"] == ["count", "step"], page["signals"]
    assert page["computeds"]["doubled"]["deps"] == ["count"]
    assert page["placement"]["count"][0] == "browser"
    assert page["placement"]["increment"][0] == "browser"
    assert "Count: 0" in page["html"] and "Counter" in page["html"]
    assert "$signal(" in page["js"] and "function increment()" in page["js"]
    assert "Count: {count}" not in page["html"]


def test_server_call_from_handler_becomes_awaited_rpc():
    src = ("from pyweb import App, server\napp = App()\n@server\ndef add(a: int, b: int) -> int:\n"
           "    return a + b\n@app.page('/')\ndef H():\n    total = 0\n"
           "    def go():\n        total = add(total, 2)\n    <button onclick={go}>{total}</button>\n")
    out = compile_source(src, filename="app.pyweb")
    js = out["pages"]["H"]["js"]
    assert "async function go()" in js
    assert 'total((await $rpc("add", {"a": total(), "b": 2})));' in js
    spec = out["rpc"][0]
    assert spec["name"] == "add" and spec["returns"] == "int"
    assert out["pages"]["H"]["placement"]["go"][0] == "browser"


def test_server_call_in_a_chained_comparison_is_sent_once():
    src = ("from pyweb import App, server\napp = App()\n@server\ndef stock(item: str) -> int:\n"
           "    return 3\n@app.page('/')\ndef H():\n    ok = False\n"
           "    def check():\n        ok = 0 < stock('pen') < 10\n    <button onclick={check}>{ok}</button>\n")
    js = compile_source(src, filename="app.pyweb")["pages"]["H"]["js"]
    assert js.count('$rpc("stock"') == 1, js          # it was written, and so sent, twice
    assert "async function check()" in js
    assert "(await (async ($t" in js                    # the value is kept by an async arrow, awaited


def test_server_only_names_cannot_reach_the_browser():
    import pytest
    from pyweb.compiler.errors import CompileError
    src = ("import sqlite3\nfrom pyweb import App\napp = App()\n@app.page('/')\ndef H():\n"
           "    n = 0\n    def go():\n        sqlite3.connect('x')\n    <button onclick={go}>{n}</button>\n")
    with pytest.raises(CompileError) as e:
        compile_source(src, filename="app.pyweb")
    assert "app.pyweb:8" in str(e.value) and "only exists on the server" in str(e.value)


def test_rpc_validation_and_dispatch():
    out = compile_source(
        "from pyweb import server\n\n@server\ndef create_user(name: str, age: int) -> str:\n    return name\n",
        filename="t.pyweb",
    )
    server = Server(out)

    def create_user(name: str, age: int) -> str:
        return f"{name}:{age}"

    server.register_rpc(create_user)
    ok = server.handle(Request("POST", "/__pyweb/rpc/create_user", body=b'{"args": {"name": "a", "age": 3}}'))
    assert ok.status == 200 and '"a:3"' in ok.body
    bad = server.handle(Request("POST", "/__pyweb/rpc/create_user", body=b'{"args": {"name": "a", "age": "x"}}'))
    assert bad.status == 422
    missing = server.handle(Request("GET", "/nope"))
    assert missing.status == 404


def test_computed_graph_and_static_page():
    out = compile_source(
        "from pyweb import App\napp = App()\n@app.page('/')\ndef Shop():\n    price = 100\n    quantity = 2\n"
        "    total = price * quantity\n    <input bind={quantity} />\n    <p>{total}</p>\n",
        filename="s.pyweb",
    )
    page = out["pages"]["Shop"]
    assert page["computeds"]["total"]["deps"] == ["price", "quantity"]
    assert ("quantity", "total") in out["graph"].edges and ("total", "__dom__") in out["graph"].edges
    static = compile_source(
        "from pyweb import App\napp = App()\n@app.page('/')\ndef H():\n    <h1>Hello</h1>\n",
        filename="h.pyweb",
    )
    assert static["pages"]["H"]["js"] == ""
    assert "<h1>Hello</h1>" in static["pages"]["H"]["html"] and "<script" not in static["pages"]["H"]["html"]


def test_secret_never_goes_to_browser():
    import pytest
    with pytest.raises(ValueError) as e:
        compile_source(
            "from pyweb import App\napp = App()\n@app.page('/')\ndef H():\n    API_TOKEN = 'x'\n    <p>{API_TOKEN}</p>\n",
            filename="x.pyweb",
        )
    assert "server secret 'API_TOKEN'" in str(e.value) and "x.pyweb:5" in str(e.value)


def test_secret_from_server_is_rejected_even_if_not_literal():
    import pytest
    src = ("import os\nfrom pyweb import App\napp = App()\n@app.page('/')\ndef H():\n"
           "    db_password = os.environ['DB_PASSWORD']\n    <p>{db_password}</p>\n")
    with pytest.raises(ValueError):
        compile_source(src, filename="x.pyweb")


_HEAD = "from pyweb import App, server\napp = App()\n"
_HANDLER = ("@app.page('/')\ndef H():\n    shown = ''\n    def go():\n        shown = {expr}\n"
            "    <button onclick={{go}}>{{shown}}</button>\n")


def _leaks(src, *needles):
    page = compile_source(src, filename="x.pyweb")["pages"]["H"]
    return [n for n in needles if n in page["js"] or n in page["html"]]


def test_module_constants_with_secrets_never_go_to_the_browser():
    """Only page variables were checked, and only by name: a module constant that a handler read was
    written into the page's JavaScript, e.g. a database address with its password."""
    import pytest
    stripe = "sk_live_" + "a1B2" * 6           # pyweb: allow-secret (made up, in a real key's format)
    cases = {
        # read by a handler: a plain name, a password inside the value
        _HEAD + "DATABASE_URL = 'postgresql://app:hunter2@db.internal/prod'\n" + _HANDLER.format(expr="DATABASE_URL"):
            ("module constant 'DATABASE_URL'", "address with a password", "x.pyweb:8"),
        # shown by markup only (no JavaScript at all): it would be in the HTML
        _HEAD + "DATABASE_URL = 'postgresql://app:hunter2@db.internal/prod'\n@app.page('/')\ndef H():\n"
                "    <p>{DATABASE_URL}</p>\n":
            ("module constant 'DATABASE_URL'", "address with a password"),
        # named like a secret
        _HEAD + "DB_PASSWORD = 'hunter2'\n" + _HANDLER.format(expr="DB_PASSWORD"):
            ("module constant 'DB_PASSWORD'", "named like a secret"),
        # a key in a known format, inside a dict, read through a helper function
        _HEAD + f"BILLING = {{'key': '{stripe}'}}\ndef label(x):\n    return BILLING['key'] + x\n"
              + _HANDLER.format(expr="label('a')"):
            ("module constant 'BILLING'", "Stripe key"),
        # a page variable with a plain name and a credential for a value
        _HEAD + "@app.page('/')\ndef H():\n    dsn = 'mysql://root:hunter2@10.0.0.5/app'\n    <p>{dsn}</p>\n":
            ("'dsn' would be sent to the browser", "address with a password"),
    }
    for src, expected in cases.items():
        with pytest.raises(ValueError) as e:
            compile_source(src, filename="x.pyweb")
        assert all(text in str(e.value) for text in expected), str(e.value)
        assert "hunter2" not in str(e.value) and stripe not in str(e.value)     # the message doesn't repeat it


def test_constants_that_are_not_secrets_still_reach_the_browser():
    # The same constant is fine while only server code reads it.
    src = (_HEAD + "DATABASE_URL = 'postgresql://app:hunter2@db.internal/prod'\n@server\ndef ping() -> str:\n"
           "    return DATABASE_URL[:10]\n" + _HANDLER.format(expr="ping()"))
    assert _leaks(src, "hunter2", "DATABASE_URL") == []
    # Numbers with secret-sounding names, and an address that only looks a little like one.
    src = (_HEAD + "TOKEN_LIMIT = 4000\nPASSWORD_MIN = 8\nSITE = 'https://example.com/a:b@c'\n"
           + _HANDLER.format(expr="str(TOKEN_LIMIT + PASSWORD_MIN) + SITE"))
    assert _leaks(src, "4000", "https://example.com/a:b@c") == ["4000", "https://example.com/a:b@c"]


def test_server_values_stay_private_unless_read():
    src = ("from pyweb import App\napp = App()\ndef load():\n    return {'name': 'a', 'hash': 'x'}\n"
           "@app.page('/')\ndef H():\n    user = load()\n    name = user['name']\n    n = 0\n"
           "    def inc():\n        n += 1\n    <p onclick={inc}>{name} {n}</p>\n")
    out = compile_source(src)
    page = out["pages"]["H"]
    assert page["state_keys"] == ["name", "n"]            # `user` (with the hash) is never sent
    assert page["placement"]["user"][0] == "server"
