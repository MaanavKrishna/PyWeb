"""Differential test: translated JS must agree with CPython.

Each expression is evaluated by Python and by Node (translated with
pyweb.compiler.pyjs, executed with the real browser runtime's ``$py``).
"""

import ast
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from pyweb.compiler.errors import CompileError
from pyweb.compiler.pyjs import CONST, ModuleContext, Translator

RUNTIME = Path(__file__).parent.parent / "pyweb" / "runtime" / "browser" / "runtime.js"

ENV = {
    "xs": [3, 1, 2], "s": "Hello, World", "d": {"a": 1, "b": 2}, "n": 7, "f": 2.5,
    "empty": [], "words": ["pear", "Apple", "fig"], "rows": [{"n": "b", "v": 2}, {"n": "a", "v": 1}],
    "none": None, "neg": -7,
}

CASES = [
    "len(xs)", "len(s)", "len(d)", "xs[0]", "xs[-1]", "xs[1:]", "xs[::-1]", "s[:5]", "s[-5:]",
    "sorted(xs)", "sorted(xs, reverse=True)", "sorted(words, key=len)", "sorted(rows, key=lambda r: r['v'])",
    "min(xs)", "max(xs)", "max(words, key=len)", "sum(xs)", "sum([0.5, 0.25])",
    "n // 2", "neg // 2", "n % 3", "neg % 3", "n / 2", "2 ** 10", "n * 2 + 1",
    "'ab' * 3", "[0] * 3", "xs + [9]", "s + '!'",
    "s.upper()", "s.lower()", "s.split(', ')", "'  x '.strip()", "'-'.join(words)", "s.replace('l', 'L')",
    "s.startswith('Hell')", "s.endswith(('x', 'd'))", "s.find('W')", "s.count('l')", "'hello world'.title()",
    "'42'.isdigit()", "'7'.zfill(3)", "'a,b,,c'.split(',')", "'a b  c'.split()",
    "d.get('a')", "d.get('z', 0)", "list(d.keys())", "list(d.values())", "list(d.items())", "'a' in d", "'z' not in d",
    "2 in xs", "5 in xs", "'World' in s", "[1, 2] == [1, 2]", "{'a': 1} == {'a': 1}", "xs == [3, 1, 2]", "xs != xs[:]",
    "1 < n < 10", "n > 10 or n < 0", "not empty", "bool(empty)", "bool(xs)", "empty or 'fallback'", "xs and 'yes'",
    "none is None", "none or 5", "'yes' if xs else 'no'", "'yes' if empty else 'no'",
    "[x * 2 for x in xs]", "[x for x in xs if x > 1]", "{k: v * 10 for k, v in d.items()}",
    "[(i, w) for i, w in enumerate(words)]", "list(zip(xs, words))", "[a + b for a in [1, 2] for b in [10, 20]]",
    "list(range(5))", "list(range(2, 10, 3))", "list(range(5, 0, -2))", "any(x > 2 for x in xs)", "all(x > 0 for x in xs)",
    "int('12')", "int(3.9)", "int(-3.9)", "float('2.5')", "str(5)", "str(None)", "str(True)", "str([1, 'a'])",
    "abs(neg)", "round(2.5)", "round(3.5)", "round(2.675, 1)", "f'{n} items'", "f'{f:.2f}'", "f'{1234567:,}'",
    "f'{s!r}'", "f'{n:>4}'", "f'{0.256:.1%}'", "'%s=%d' % ('n', n)", "'{} and {}'.format(1, 'b')",
    "dict(a=1, b=2)", "isinstance(xs, list)", "isinstance(s, (int, str))", "isinstance(n, float)",
    "isinstance(f, float)", "isinstance(d, dict)", "isinstance(none, str)", "isinstance(True, int)", "list(reversed(xs))", "chr(65)", "ord('A')", "len({1, 2, 2})", "[w.lower() for w in words if 'p' in w.lower()]",
]


def translate(expr):
    ctx = ModuleContext("<test>")
    scope = ctx.module_scope().child({k: CONST for k in ENV})
    return Translator(ctx).expr(ast.parse(expr, mode="eval").body, scope)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_translated_expressions_match_python(tmp_path):
    _check(CASES, tmp_path)


#: Python 3.15 (PEP 798): unpacking in comprehensions.
CASES_315 = [
    "[*r for r in [[1, 2], [3], []]]", "[*w for w in words if len(w) > 3]", "list((*r for r in [[1], [2, 3]]))",
    "sorted({*r for r in [[1, 2], [2, 3]]})", "{**r for r in [{'a': 1}, {'b': 2}, {'a': 3}]}",
    "[*range(n) for n in [1, 2, 3]]", "[*d for d in [d, {'z': 0}]]",
]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.skipif(__import__("sys").version_info < (3, 15), reason="Python 3.15 syntax")
def test_python_315_comprehension_unpacking(tmp_path):
    _check(CASES_315, tmp_path)


def _check(cases, tmp_path):
    js_lines = [f"import {{ py as $py }} from {json.dumps(RUNTIME.as_uri())};"]
    for k, v in ENV.items():
        js_lines.append(f"const {k} = {json.dumps(v)};")
    js_lines.append("const out = [];")
    for expr in cases:
        js = translate(expr)
        js_lines.append(f"try {{ out.push({{ok: true, v: {js}}}); }} catch (e) {{ out.push({{ok: false, e: String(e)}}); }}")
    js_lines.append("console.log(JSON.stringify(out));")
    mod = tmp_path / "t.mjs"
    mod.write_text("\n".join(js_lines))
    res = subprocess.run(["node", str(mod)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    results = json.loads(res.stdout)
    mismatches = []
    for expr, got in zip(cases, results):
        want = eval(expr, {}, dict(ENV))  # noqa: S307 - fixed test corpus
        want = json.loads(json.dumps(want if not isinstance(want, set) else sorted(want)))
        if not got["ok"] or got["v"] != want:
            mismatches.append((expr, want, got))
    assert not mismatches, "\n".join(f"{e}: python={w!r} js={g!r}" for e, w, g in mismatches)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_python_errors_surface_in_js(tmp_path):
    cases = {"xs[10]": "IndexError", "d['zz']": "KeyError", "int('x')": "ValueError",
             "s + 1": "TypeError", "n // 0": "ZeroDivisionError", "xs.index(99)": "ValueError"}
    lines = [f"import {{ py as $py }} from {json.dumps(RUNTIME.as_uri())};"]
    lines += [f"const {k} = {json.dumps(v)};" for k, v in ENV.items()]
    lines.append("const out = {};")
    for expr in cases:
        lines.append(f"try {{ {translate(expr)}; out[{json.dumps(expr)}] = null; }} "
                     f"catch (e) {{ out[{json.dumps(expr)}] = e.type || e.name; }}")
    lines.append("console.log(JSON.stringify(out));")
    mod = tmp_path / "e.mjs"
    mod.write_text("\n".join(lines))
    res = subprocess.run(["node", str(mod)], capture_output=True, text=True, timeout=60)
    assert json.loads(res.stdout) == cases


@pytest.mark.parametrize("src, msg", [
    ("open('x')", "not defined in browser code"),
    ("(y := 1)", "walrus"),
    ("[*xs] if xs else 1", None),
])
def test_unsupported_constructs_are_compile_errors(src, msg):
    if msg is None:
        translate(src)
        return
    with pytest.raises(CompileError) as e:
        translate(src)
    assert msg in str(e.value)


# --- chained comparisons: Python evaluates each operand once ---------------------------------------

def test_chained_comparison_repeats_only_names_and_literals():
    assert translate("1 < n < 10") == "((1 < n) && (n < 10))"            # a name: no helper needed
    js = translate("1 < len(xs) < 10")
    assert js.count("$py.len(xs)") == 1, js                               # a call: written (and run) once


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_chained_comparison_evaluates_the_middle_operand_once(tmp_path):
    """``lo < f() < hi`` used to call ``f`` twice: a random number compared against two bounds was two
    different numbers, and a server call in the middle ran twice."""
    ctx = ModuleContext("<test>")
    scope = ctx.module_scope().child({k: CONST for k in ("tick", "calls", "boom")})

    def tr(expr):
        return Translator(ctx).expr(ast.parse(expr, mode="eval").body, scope)

    cases = {
        "0 < tick() < 2": [True, 1],                     # tick() returns 1, 2, 3, ...: once → 1, inside (0, 2)
        "0 < tick() < tick() < 3": [True, 2],            # 1 < 2 < 3: two calls, not three
        "5 < tick() < boom()": [False, 1],               # short-circuit: the right side never runs
        "0 < tick() <= 1 < tick() in [2]": [True, 2],    # mixed operators, the second middle is a literal
    }
    lines = [f"import {{ py as $py }} from {json.dumps(RUNTIME.as_uri())};",
             "let calls = 0; const tick = () => ++calls; const boom = () => { throw new Error('evaluated'); };",
             "const out = {};"]
    for expr in cases:
        lines.append(f"calls = 0; out[{json.dumps(expr)}] = [{tr(expr)}, calls];")
    lines.append("console.log(JSON.stringify(out));")
    mod = tmp_path / "chain.mjs"
    mod.write_text("\n".join(lines))
    res = subprocess.run(["node", str(mod)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == cases


# --- nonlocal ---------------------------------------------------------------------------------------

NONLOCAL = '''
def run():
    total = 0
    seen = []
    def add(x):
        nonlocal total
        total += x
        seen.append(x)
        local_only = x * 2          # still a variable of add()
        return local_only
    last = add(2) + add(3)
    return [total, seen, last]
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_nonlocal_assigns_to_the_enclosing_functions_variable(tmp_path):
    """``nonlocal`` was ignored: the inner function got its own ``let total``, so the outer one never
    changed (and ``total += x`` started from undefined)."""
    ctx = ModuleContext("<test>")
    js = Translator(ctx).function(ast.parse(NONLOCAL).body[0], ctx.module_scope())
    assert js.count("let total") + js.count(", total") == 1, js       # declared once, in run()
    assert "let local_only" in js
    mod = tmp_path / "nonlocal.mjs"
    mod.write_text(f"import {{ py as $py }} from {json.dumps(RUNTIME.as_uri())};\n{js}\n"
                   "console.log(JSON.stringify(run()));")
    res = subprocess.run(["node", str(mod)], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    scope = {}
    exec(NONLOCAL, scope)  # noqa: S102 - fixed test source
    assert json.loads(res.stdout) == scope["run"]() == [5, [2, 3], 10]


# --- lines that used to give a different answer in the browser than in Python --------------------------
# Each list below failed before its fix: the browser printed something else, with no error.

FORMAT_CASES = [
    # f-strings: the integer bases, with and without sign, prefix, padding and alignment
    "f'{255:x}'", "f'{255:X}'", "f'{255:o}'", "f'{255:b}'", "f'{255:08b}'", "f'{255:#x}'", "f'{255:#010x}'",
    "f'{neg:x}'", "f'{neg:08b}'", "f'{neg:#06x}'", "f'{n:+x}'", "f'{n:>8x}|'", "f'{n:<8b}|'", "f'{n:*^9o}|'",
    # exponent form: Python writes at least two exponent digits
    "f'{12345.678:e}'", "f'{12345.678:.2e}'", "f'{0.000123:.3E}'", "f'{12345.678:12.3e}|'", "f'{1e100:.1e}'",
    # what already worked still does, and F is f
    "f'{f:.2f}'", "f'{f:8.3f}|'", "f'{f:<8.3f}|'", "f'{f:+.1f}'", "f'{f:F}'", "f'{n:5d}|'", "f'{n:-d}'",
    "f'{1234567:,}'", "f'{0.256:.1%}'", "f'{s:>14}|'", "f'{s:^15}|'", "f'{s:.5}'",
    # zero padding goes after the sign; with an alignment, "0" is only the fill
    "f'{neg:05d}'", "f'{neg:08.2f}'", "f'{n:+06d}'", "f'{n:05d}'", "f'{neg:>06d}'", "f'{neg:<06d}|'", "f'{neg:^07d}|'",
    "f'{neg:x<6d}'", "f'{neg:6d}'", "'%05d' % neg", "'%+06d' % n", "'{:05d}'.format(neg)", "format(neg, '05d')",
    # format() and str.format() with the same specs
    "format(255, 'x')", "format(255, '#010b')", "format(f, '.2f')", "format(12345.678, '.3e')", "format(n, ',')",
    "'{:x} and {:>6.2f}|'.format(255, f)", "'{0:b}-{0:o}-{1!r:>8}'.format(5, 'ab')", "'{n:#x} {s}'.format(n=n, s=s)",
    "'{{{:X}}}'.format(255)", "'{:e}'.format(0.5)", "'{} and {:.1f}'.format(s, f)",
    # % formatting: widths, flags and precisions
    "'%5.2f' % 3.14159", "'%5.2f|%-4d|%s' % (3.14159, 7, None)", "'%05d' % 42", "'%+d' % 42", "'%x' % 255",
    "'%#X' % 255", "'%o' % 8", "'%14s|' % s", "'%-14s|' % s", "'%.2s' % s", "'%r' % s", "'%5.1f%%' % 99.5",
    "'%e' % 12345.678", "'%10.3e|' % 12345.678", "'%3d|%3d' % (1, 22)", "'100%% of %s' % s", "'%i' % n",
    "'%d items' % 3", "'%s=%d' % ('n', n)", "'%.3f' % f", "'%d%%' % n",
    "(lambda pair: '%3d|%-3d|' % pair)((1, 2))", "(lambda v: '%6.1f|' % v)(f)",
]

OPERATOR_CASES = [
    # << and >> are not limited to 32 bits
    "1 << 40", "1 << 3", "neg << 2", "n << 31", "1024 >> 3", "neg >> 1", "2 ** 40 >> 3", "(1 << 32) + 1",
    # | & ^ - on sets, | on dicts; the same operators on whole numbers are unchanged
    "sorted({1, 2} | {2, 3})", "sorted({1, 2} & {2, 3})", "sorted({1, 2} ^ {2, 3})", "sorted({1, 2} - {2, 3})",
    "sorted(set(xs) - {1})", "sorted(set(xs) | {9})", "len({1, 2} | {2, 3})", "str({1, 2} | {2, 3})",
    "(lambda a, b: sorted(a | b))({1, 2}, {2, 3})", "(lambda a, b: sorted(a & b))({1, 2}, {2, 3})",
    "(lambda a, b: sorted(a ^ b))({1, 2}, {2, 3})", "d | {'c': 3}", "d | {'a': 9}", "{'z': 0} | d",
    "6 | 3", "6 & 3", "6 ^ 3", "n | 8", "n & 3", "n ^ n", "(lambda a, b: a | b)(6, 3)", "(lambda a, b: a & b)(6, 3)",
    # True == 1 and False == 0, as in Python
    "1 == True", "0 == False", "True == 1", "n == True", "(n - 6) == True", "(n - 7) == False", "(n - 6) != True",
    "(not empty) == True", "bool(xs) == False", "s == True", "none == False", "none != True", "True == True",
    # text methods that used to fail when the code ran
    "list('a b c'.partition(' '))", "list('abc'.partition('x'))", "list('a b c'.rpartition(' '))",
    "list(s.partition(', '))", "'Hello'.swapcase()", "s.swapcase()", "'prefix-body'.removeprefix('prefix-')",
    "s.removeprefix('Hello, ')", "s.removeprefix('World')", "s.removesuffix('World')", "s.removesuffix('')",
    # round(x, n) goes by the number itself, not by x * 10**n
    "round(2.675, 2)", "round(0.285, 2)", "round(1234.5678, 1)", "round(-2.675, 2)", "round(f, 1)", "round(n, 2)",
    "round(1234.5678, -2)", "round(2.5)", "round(3.5)",
]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_format_specs_match_python(tmp_path):
    _check(FORMAT_CASES, tmp_path)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_operators_and_methods_match_python(tmp_path):
    _check(OPERATOR_CASES, tmp_path)


@pytest.mark.parametrize("src, msg", [
    # a format the browser would print differently is refused, not printed differently
    ("f'{n:g}'", "format spec 'g' is not supported in browser code"),
    ("f'{n:n}'", "format spec 'n' is not supported"),
    ("f'{n:c}'", "format spec 'c' is not supported"),
    ("f'{n:_}'", "'_' as a thousands separator"),
    ("f'{n:=8}'", "'=' alignment"),
    ("f'{n: d}'", "the ' ' sign option"),
    ("f'{f:#.2f}'", "'#' goes with"),
    ("f'{n:,x}'", "can't be used with the 'x' type"),
    ("f'{n:08e}'", "can't be used with the 'e' type"),
    ("f'{n:012,}'", "',' together with zero padding"),
    ("f'{n:q}'", "not a format spec Python accepts"),
    ("format(n, 'g')", "format spec 'g' is not supported"),
    ("'{:g}'.format(n)", "format spec 'g' is not supported"),
    ("'{:x}'.format(*xs)", "use an f-string"),
    ("'%g' % f", "the 'g' conversion is not supported"),
    ("'%c' % n", "the 'c' conversion is not supported"),
    ("'%(a)5d' % d", "is not supported in browser code; use an f-string"),
    ("'%*d' % (5, n)", "is not supported in browser code; use an f-string"),
    ("'%5d %5d' % (n,)", "2 % conversions but 1 values"),
    ("'%5d %' % n", "incomplete format"),
    # whole numbers the browser can't hold: a literal was already refused, a power of literals is too
    ("2 ** 64", "integers beyond 2**53"),
    ("10 ** 21", "integers beyond 2**53"),
    ("-(2 ** 60)", "integers beyond 2**53"),
    ("2 ** 100000", "integers beyond 2**53"),
    # Python methods with no browser version used to fail only when the handler ran
    ("s.casefold()", ".casefold() is not supported in browser code"),
    ("s.rsplit(',', 1)", ".rsplit() is not supported in browser code"),
    ("d.popitem()", ".popitem() is not supported in browser code"),
    ("{1}.issubset({1, 2})", ".issubset() is not supported in browser code"),
])
def test_what_the_browser_would_get_wrong_is_a_compile_error(src, msg):
    with pytest.raises(CompileError) as e:
        translate(src)
    assert msg in str(e.value)


def test_compile_time_changes_leave_other_code_alone():
    # Powers the browser can hold, and powers of names, still compile.
    for src in ("2 ** 53", "2 ** 10", "(-2) ** 3", "2 ** -1", "n ** 80", "2 ** n", "1.5 ** 2000"):
        translate(src)
    # Whole-number literals keep JavaScript's own operators (no helper function around them).
    assert translate("6 | 3") == "(6 | 3)"
    assert translate("n & 1") == "(n & 1)"
    # A method of the same name on an object from JavaScript is still that object's own.
    assert translate("window.editor.partition(2)") == "window.editor.partition(2)"
    assert translate("navigator.thing.casefold()") == "navigator.thing.casefold()"
    # Specs and templates the runtime already formats are passed to it unchanged.
    assert translate("f'{f:.2f}'") == '`${$py.format(f, ".2f")}`'
    assert translate("'%s=%d' % ('n', n)") == '$py.mod("%s=%d", ["n", n])'
    assert "$py.m(" in translate("'{} and {}'.format(1, 'b')")
