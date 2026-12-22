"""Python → JavaScript translation for browser-placed code.

PyWeb compiles a *defined subset* of Python to JavaScript: the code in
event handlers, `{expressions}` in markup, derived values and module-level
helper functions that browser code calls. Anything outside the subset is
a :class:`CompileError` with the `.pyweb` line, never silently wrong JS.

Python semantics are kept where JavaScript differs (truthiness of empty
lists, ``==`` on lists/dicts, negative indexing, ``//`` and ``%``, string
and list methods, ``KeyError``/``IndexError``) through small helpers in
the browser runtime (``$py.*``).

State is reactive: reading a page signal emits ``name()``; assigning it
emits ``name(value)``; mutating it in place (``todos.append(x)``,
``todos[i]["done"] = True``) becomes a copy-on-write update so every
dependent DOM node refreshes.
"""

from __future__ import annotations

import ast
import json
import math
import re
import string

from .errors import CompileError

#: Python builtins available in browser code (→ ``$py.<name>``).
BUILTINS = frozenset({
    "len", "str", "int", "float", "bool", "abs", "min", "max", "sum", "round",
    "range", "sorted", "reversed", "enumerate", "zip", "list", "dict", "set",
    "tuple", "any", "all", "chr", "ord", "isinstance", "print", "repr",
})

#: Real JavaScript globals usable directly from browser code.
JS_GLOBALS = frozenset({
    "window", "document", "console", "Math", "JSON", "Date", "localStorage",
    "sessionStorage", "navigator", "location", "history", "setTimeout",
    "setInterval", "clearTimeout", "clearInterval", "fetch", "alert", "confirm",
    "prompt", "requestAnimationFrame", "Intl", "URL", "URLSearchParams",
    "Promise", "Number", "String", "Array", "Object", "Event", "CustomEvent",
    "FormData", "Blob", "crypto", "performance", "structuredClone",
})

#: JavaScript classes that only work with ``new``: calling one from browser code constructs it
#: (``Blob(["x"])`` is ``new Blob(["x"])``).
JS_CONSTRUCTORS = frozenset({"Date", "URL", "URLSearchParams", "Blob", "FormData", "Event", "CustomEvent",
                             "Promise"})

#: Python methods dispatched through ``$py.m`` (strings, lists, dicts, sets).
PY_METHODS = frozenset({
    "append", "extend", "insert", "pop", "remove", "index", "count", "clear",
    "sort", "reverse", "copy", "get", "keys", "values", "items", "update",
    "setdefault", "add", "discard", "upper", "lower", "strip", "lstrip",
    "rstrip", "split", "splitlines", "join", "replace", "startswith",
    "endswith", "find", "rfind", "title", "capitalize", "isdigit",
    "isnumeric", "isalpha", "isalnum", "isspace", "isupper", "islower",
    "zfill", "ljust", "rjust", "center", "format",
})

#: Text methods written out where they are called (no runtime code): the JavaScript checks that the
#: value is text first, so an object from JavaScript with a method of the same name keeps its own.
INLINE_STR_METHODS = {
    "partition": (1, "(($s, $p, $i = $s.indexOf($p)) => $i < 0 ? [$s, \"\", \"\"] : "
                     "[$s.slice(0, $i), $p, $s.slice($i + $p.length)])"),
    "rpartition": (1, "(($s, $p, $i = $s.lastIndexOf($p)) => $i < 0 ? [\"\", \"\", $s] : "
                      "[$s.slice(0, $i), $p, $s.slice($i + $p.length)])"),
    "removeprefix": (1, "(($s, $p) => $s.startsWith($p) ? $s.slice($p.length) : $s)"),
    "removesuffix": (1, "(($s, $p) => $p && $s.endsWith($p) ? $s.slice(0, -$p.length) : $s)"),
    "swapcase": (0, "(($s) => [...$s].map(($c) => $c === $c.toUpperCase() ? $c.toLowerCase() : "
                    "$c.toUpperCase()).join(\"\"))"),
}

#: Python methods browser code doesn't have. Called on text, a list, a dict or a set they used to fail
#: only when the code ran ("... is not a function"); now the compiler says so. (Names that JavaScript
#: objects commonly have, such as ``encode`` or ``translate``, are not listed.)
UNSUPPORTED_METHODS = frozenset({
    "casefold", "rsplit", "rindex", "expandtabs", "isdecimal", "isidentifier", "istitle", "isprintable",
    "isascii", "format_map", "popitem", "issubset", "issuperset", "isdisjoint", "symmetric_difference",
    "intersection_update", "difference_update", "symmetric_difference_update",
})

#: Python's format-spec mini-language: [[fill]align][sign][z][#][0][width][grouping][.precision][type]
_FORMAT_SPEC = re.compile(r"(?:(.)?([<>=^]))?([+\- ])?(z)?(#)?(0)?(\d+)?([,_])?(?:\.(\d+))?([bcdeEfFgGnosxX%])?", re.S)
#: One conversion of %-formatting: %[(name)][flags][width][.precision]type
_PERCENT = re.compile(r"%(?:\((\w*)\))?([-+ #0]*)(\*|\d+)?(?:\.(\*|\d*))?(.)", re.S)
_INT_BASES = {"b": (2, "0b"), "o": (8, "0o"), "x": (16, "0x"), "X": (16, "0X")}

#: Methods that mutate their receiver (→ copy-on-write on state).
MUTATING = frozenset({
    "append", "extend", "insert", "pop", "remove", "clear", "sort", "reverse",
    "update", "setdefault", "add", "discard",
})

#: Calls that always produce a boolean (skip the truthiness helper).
BOOL_CALLS = frozenset({"bool", "isinstance", "any", "all", "callable"})
BOOL_METHODS = frozenset({
    "startswith", "endswith", "isdigit", "isnumeric", "isalpha", "isalnum",
    "isspace", "isupper", "islower", "includes",
})

#: Python's math module in browser code: the same names on JavaScript's Math (no runtime code).
MATH = {
    "pi": "Math.PI", "e": "Math.E", "tau": "(2 * Math.PI)", "inf": "Infinity", "nan": "NaN",
    "sqrt": "Math.sqrt", "floor": "Math.floor", "ceil": "Math.ceil", "trunc": "Math.trunc", "fabs": "Math.abs",
    "exp": "Math.exp", "log10": "Math.log10", "log2": "Math.log2", "log1p": "Math.log1p", "pow": "Math.pow",
    "log": "((x, b) => (b === undefined ? Math.log(x) : Math.log(x) / Math.log(b)))",
    "sin": "Math.sin", "cos": "Math.cos", "tan": "Math.tan", "asin": "Math.asin", "acos": "Math.acos",
    "atan": "Math.atan", "atan2": "Math.atan2", "sinh": "Math.sinh", "cosh": "Math.cosh", "tanh": "Math.tanh",
    "hypot": "Math.hypot", "copysign": "((a, b) => Math.sign(b) * Math.abs(a))",
    "degrees": "((x) => x * 180 / Math.PI)", "radians": "((x) => x * Math.PI / 180)",
    "isfinite": "Number.isFinite", "isnan": "Number.isNaN", "isinf": "((x) => x === Infinity || x === -Infinity)",
}

#: Helpers the parser writes for motion attributes (pyweb/motion.py): the spec as JSON; the
#: initial pose is the server's job (motion.js applies it before paint in the browser).
MOTION_HELPERS = {"__pw_motion__": "JSON.stringify", "__pw_initial__": "((i, s) => s)"}

JS_RESERVED = frozenset({
    "arguments", "await", "case", "catch", "const", "debugger", "default",
    "delete", "do", "enum", "eval", "export", "extends", "function",
    "implements", "instanceof", "interface", "let", "new", "package",
    "private", "protected", "public", "static", "super", "switch", "this",
    "throw", "typeof", "var", "void", "undefined", "NaN", "Infinity",
    "yield", "null", "true", "false",
})

# Name kinds in a Scope.
SIGNAL = "signal"          # read: name()      write: name(v)
COMPUTED = "computed"      # read: name()      write: error
PROP = "prop"              # component prop getter: read name()
VALUE = "value"            # plain JS binding (locals, loop vars, params)
CONST = "const"            # read-only plain binding
HANDLER = "handler"        # browser function defined in the page
SERVER = "server"          # @server function: call → await RPC
HELPER = "helper"          # module-level function compiled on demand
MODCONST = "modconst"      # module-level literal constant
COMPONENT = "component"
SERVER_ONLY = "server_only"  # exists only on the server (imports, models, ...)

REACTIVE_KINDS = (SIGNAL, COMPUTED, PROP)


def jsname(name):
    return name + "_" if name in JS_RESERVED else name


class Scope:
    def __init__(self, parent=None, names=None, kind="block"):
        self.parent = parent
        self.names = dict(names or {})
        self.kind = kind

    def visible(self):
        """Every name this scope and its parents define (for "did you mean")."""
        out, s = set(), self
        while s is not None:
            out.update(s.names)
            s = s.parent
        return out

    def lookup(self, name):
        s = self
        while s is not None:
            if name in s.names:
                return s.names[name]
            s = s.parent
        return None

    def child(self, names=None, kind="block"):
        return Scope(self, names, kind)


class ModuleContext:
    """Module-level facts the translator needs (filled by the lowering pass)."""

    def __init__(self, filename="<pyweb>"):
        self.filename = filename
        self.app_config = {}       # literal App(...) keyword arguments
        self.layouts = {}          # name -> PageInfo for @app.layout functions
        self.builtin_components = {}  # local name -> built-in ("Markdown")
        self.live_names = set()    # local names of pyweb.live
        self.server_fns = {}       # name -> [param names]
        self.stream_fns = set()    # server functions that `yield` (streamed to the browser)
        self.helpers = {}          # name -> FunctionDef
        self.modconsts = {}        # name -> python value
        self.components = {}       # name -> component info (local or imported)
        self.imported_components = {}  # local name -> (library, name in that file)
        self.libraries = []        # other .pyweb files imported directly
        self.npm_bindings = {}     # local name -> (specifier, export, line)
        self.npm_aliases = {}      # JS alias -> (specifier, export), including imported files
        self.server_only = {}      # name -> reason
        self.browser_globals = {}  # name -> js expression (pyweb.browser imports)
        self.math_names = set()    # local names of `import math`
        self.uses_motion = False   # motion attributes or pyweb.motion in browser code
        # results of on-demand helper compilation
        self.helper_js = {}        # name -> js source
        self.helper_async = {}     # name -> bool
        self.used_consts = set()
        self.used_helpers = []
        self.rpc_calls = {}        # rpc name -> set of caller names

    def module_scope(self):
        names = {}
        for n in self.server_only:
            names[n] = SERVER_ONLY
        for n in self.modconsts:
            names[n] = MODCONST
        for n in self.helpers:
            names[n] = HELPER
        for n in self.server_fns:
            names[n] = SERVER
        for n in self.components:
            names[n] = COMPONENT
        for n in self.browser_globals:
            names[n] = "browser_global"
        return Scope(None, names, kind="module")


class _Fn:
    """Per-function translation state."""

    def __init__(self, name):
        self.name = name
        self.is_async = False


#: Names that say "this is a credential" (page variables and module constants read by browser code).
SECRET_NAME = re.compile(r"(?i)(secret|password|passwd|api_?key|token|private_?key|credential)")


def secret_reason(name, value):
    """Why a literal value mustn't reach the browser (text for an error message), or None.

    The value itself decides first (a key in a known format, an address with a password in it), so a
    plain name such as ``DATABASE_URL`` doesn't hide it; then the name does, for text values.
    """
    from ..secret_scan import credential_in
    found = credential_in(value)
    if found:
        return f"holds what looks like a credential ({found})"
    if SECRET_NAME.search(name) and isinstance(value, (str, bytes)) and value:
        return "is named like a secret"
    return None


def _int_const(node):
    """The value of a whole-number literal (``7``, ``-7``), else None."""
    sign = 1
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node, sign = node.operand, -1
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return sign * node.value
    return None


def _is_set(node):
    """True for an expression that is a set as written: ``{1, 2}``, a set comprehension, ``set(...)``."""
    return isinstance(node, (ast.Set, ast.SetComp)) or (
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("set", "frozenset"))


def _repeatable(node):
    """True when evaluating ``node`` twice cannot differ from evaluating it once (a name or a literal)."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        node = node.operand
    return isinstance(node, (ast.Name, ast.Constant))


class Translator:
    def __init__(self, ctx: ModuleContext):
        self.ctx = ctx
        self.fn_stack = []
        self._tmp = 0

    # ------------------------------------------------------------ errors
    def error(self, node, msg):
        return CompileError(msg, getattr(node, "lineno", None), self.ctx.filename)

    def tmp(self, base="t"):
        self._tmp += 1
        return f"${base}{self._tmp}"

    def mark_async(self):
        if self.fn_stack:
            self.fn_stack[-1].is_async = True

    # ------------------------------------------------------------- names
    def read_name(self, node, scope):
        name = node.id
        if name in MOTION_HELPERS:
            self.ctx.uses_motion = True
            return MOTION_HELPERS[name]
        kind = scope.lookup(name)
        js = jsname(name)
        if kind in REACTIVE_KINDS:
            return f"{js}()"
        if kind in (VALUE, CONST, HANDLER):
            return js
        if kind == MODCONST:
            why = secret_reason(name, self.ctx.modconsts.get(name))
            if why:           # the constant's value would be written into the page's JavaScript
                raise self.error(node, f"module constant {name!r} would be sent to the browser (browser code "
                                       f"reads it here), and it {why}. Keep secrets inside @server functions")
            self.ctx.used_consts.add(name)
            return js
        if kind == HELPER:
            self.compile_helper(name, node)
            return js
        if kind == COMPONENT:
            return js
        if kind == "browser_global":
            return self.ctx.browser_globals[name]
        if kind == SERVER:
            raise self.error(node, f"server function {name!r} must be called, e.g. {name}(...); "
                                   "it cannot be passed around in browser code")
        if kind == SERVER_ONLY:
            raise self.error(node, f"{name!r} only exists on the server "
                                   f"({self.ctx.server_only[name]}). Browser code cannot use it; "
                                   "wrap the work in an @server function and call that instead")
        if name in BUILTINS:
            return f"$py.{name}"
        if name in JS_GLOBALS:
            return name
        from .errors import did_you_mean
        known = scope.visible() | set(self.ctx.browser_globals) | set(self.ctx.server_fns) | set(BUILTINS)
        raise self.error(node, f"name {name!r} is not defined in browser code{did_you_mean(name, known)}")

    def is_reactive(self, node, scope):
        """Does evaluating ``node`` read a signal, computed or prop?"""
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if scope.lookup(sub.id) in REACTIVE_KINDS:
                    return True
        return False

    # ------------------------------------------------------- expressions
    def expr(self, node, scope):
        m = getattr(self, "x_" + type(node).__name__, None)
        if m is None:
            raise self.error(node, f"{type(node).__name__} expressions are not supported in browser code")
        return m(node, scope)

    def x_Constant(self, node, scope):
        v = node.value
        if v is None:
            return "null"
        if v is True:
            return "true"
        if v is False:
            return "false"
        if isinstance(v, str):
            return json.dumps(v)
        if isinstance(v, int):
            if abs(v) > 2 ** 53:
                raise self.error(node, "integers beyond 2**53 cannot be represented exactly in the browser")
            return str(v)
        if isinstance(v, float):
            if math.isinf(v):
                return "Infinity" if v > 0 else "-Infinity"
            if math.isnan(v):
                return "NaN"
            return repr(v)
        if v is Ellipsis:
            return "null"
        raise self.error(node, f"{type(v).__name__} literals are not supported in browser code")

    def x_Name(self, node, scope):
        if node.id == "self":
            raise self.error(node, "classes are not supported in browser code")
        return self.read_name(node, scope)

    def x_JoinedStr(self, node, scope):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value).replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${"))
            else:
                parts.append("${" + self.formatted(v, scope) + "}")
        return "`" + "".join(parts) + "`"

    def formatted(self, v, scope):
        inner = self.expr(v.value, scope)
        if v.conversion == ord("r"):
            inner = f"$py.repr({inner})"
        if v.format_spec is not None:
            spec = v.format_spec
            if (isinstance(spec, ast.JoinedStr) and len(spec.values) == 1
                    and isinstance(spec.values[0], ast.Constant)):
                return self.format_js(v, inner, spec.values[0].value)
            return f"$py.format({inner}, {self.expr(spec, scope)})"
        return f"$py.str({inner})"

    def format_js(self, node, inner, spec):
        """JS for ``format(inner, spec)`` where ``spec`` is written in the source.

        The runtime formats the common specs (``.2f``, ``,``, ``>8``, ``%``). The rest of Python's
        mini-language is written out here (``x``, ``o``, ``b``, ``e``), or refused: a spec the browser
        would get wrong is a compile error, not different output.
        """
        def unsupported(why):
            return self.error(node, f"format spec {spec!r} is not supported in browser code: {why}")

        m = _FORMAT_SPEC.fullmatch(spec)
        if m is None:
            raise unsupported("it is not a format spec Python accepts")
        fill, align, sign, z, alt, zero, width, group, prec, typ = m.groups()
        if align == "=":
            raise unsupported("'=' alignment")
        if sign == " ":
            raise unsupported("the ' ' sign option")
        if z:
            raise unsupported("the 'z' option")
        if group == "_":
            raise unsupported("'_' as a thousands separator; use ','")
        if typ in ("g", "G", "n", "c"):
            raise unsupported(f"the {typ!r} type; use 'f', 'e' or 'd'")
        if alt and typ not in _INT_BASES:
            raise unsupported("'#' goes with the 'x', 'o' and 'b' types only")
        plus = "+" if sign == "+" else ""
        pad = (fill or "") + (align or "")                 # "" or e.g. "*^"
        if typ in _INT_BASES:
            if group or prec is not None:
                raise unsupported(f"',' and a precision can't be used with the {typ!r} type")
            base, prefix = _INT_BASES[typ]
            head = f'($n < 0 ? "-" : {json.dumps(plus)})' + (f" + {json.dumps(prefix)}" if alt else "")
            digits = f"Math.abs($n).toString({base})" + (".toUpperCase()" if typ == "X" else "")
            if zero and not align:                         # zeros go between the sign and the digits
                body = f"(($h) => $h + {digits}.padStart({int(width or 0)} - $h.length, \"0\"))({head})"
            else:
                body = f"{head} + {digits}"
            js = f"(($n) => {body})(Math.trunc({inner}))"
            if width and (align or not zero):
                js = f"$py.format({js}, {json.dumps((pad or '>') + width)})"
            return js
        if typ in ("e", "E"):
            if group or zero:
                raise unsupported(f"',' and zero padding can't be used with the {typ!r} type")
            # JavaScript writes the exponent as e+4; Python writes at least two digits: e+04.
            js = (f"$py.format({inner}, {json.dumps(plus + '.' + (prec or '6') + 'e')})"
                  ".replace(/e([+-])(\\d)$/, \"e$10$2\")") + (".toUpperCase()" if typ == "E" else "")
            if width:
                js = f"$py.format({js}, {json.dumps((pad or '>') + width)})"
            return js
        if typ == "F":
            typ = "f"
        if zero and group:
            raise unsupported("',' together with zero padding")
        if zero and align:                                 # Python: an alignment turns "0" into the fill
            pad, zero = (fill or "0") + align, None
        rebuilt = pad + plus + (zero or "") + (width or "") + (group or "") + \
            ("." + prec if prec is not None else "") + (typ or "")
        return f"$py.format({inner}, {json.dumps(rebuilt)})"

    def str_format_js(self, node, template, scope):
        """JS for ``"template".format(...)`` with the template written in the source, when a field has
        a format spec the runtime doesn't know (``{:x}``, ``{:e}``, ...); otherwise None and the runtime
        formats it as before."""
        try:
            fields = list(string.Formatter().parse(template))
        except ValueError as e:
            raise self.error(node, f"str.format(): {e}") from None
        plain = lambda spec: self.format_js(node, "$v", spec) == f"$py.format($v, {json.dumps(spec)})"  # noqa: E731
        if all(not spec or "{" in spec or plain(spec) for _, _, spec, _ in fields):
            return None
        if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
            raise self.error(node, "str.format() with * or ** and this format spec is not supported "
                                   "in browser code; use an f-string")
        names = [f"$a{i}" for i in range(len(node.args))] + [f"$k_{k.arg}" for k in node.keywords]
        given = [self.expr(a, scope) for a in node.args] + [self.expr(k.value, scope) for k in node.keywords]
        parts, auto = [], 0
        for literal, name, spec, conversion in fields:
            if literal:
                parts.append(json.dumps(literal))
            if name is None:
                continue
            if name == "":
                name, auto = str(auto), auto + 1
            ref = f"$a{name}" if name.isdigit() else f"$k_{name}"
            if ref not in names or (spec and "{" in spec) or conversion == "a":
                raise self.error(node, f"str.format(): the field {{{name}}} is not supported in browser code "
                                       "together with this format spec; use an f-string")
            if conversion:
                ref = f"$py.{'repr' if conversion == 'r' else 'str'}({ref})"
            parts.append(self.format_js(node, ref, spec) if spec else f"$py.str({ref})")
        body = " + ".join(parts) or '""'
        return f"(({', '.join(names)}) => {body})({', '.join(given)})"

    def percent_js(self, node, template, rnode, scope):
        """JS for ``"template" % values`` with the template written in the source, or None to leave it
        to the runtime (which knows ``%s %d %r %f %.2f``): widths, flags and the other types are
        translated here through :meth:`format_js`."""
        found = list(_PERCENT.finditer(template))
        simple = all(not m.group(1) and not m.group(2) and not m.group(3)
                     and (m.group(5) in "sdr%" and m.group(4) is None or m.group(5) == "f") for m in found)
        if simple or "%" not in template:
            return None
        if template.count("%") != sum(2 if m.group(5) == "%" else 1 for m in found):
            raise self.error(node, "incomplete format in the text before `%`")
        conversions = [m for m in found if m.group(5) != "%"]
        for m in conversions:
            if m.group(1) is not None or "*" in (m.group(3), m.group(4)):
                raise self.error(node, f"{m.group(0)!r} is not supported in browser code; use an f-string")
        if isinstance(rnode, ast.Tuple):
            if len(rnode.elts) != len(conversions):
                raise self.error(node, f"the text has {len(conversions)} % conversions "
                                       f"but {len(rnode.elts)} values are given")
            values, wrap = [self.expr(e, scope) for e in rnode.elts], None
        elif len(conversions) == 1:
            values, wrap = [self.expr(rnode, scope)], None
        else:
            values, wrap = [f"$t[{i}]" for i in range(len(conversions))], self.expr(rnode, scope)
        parts, pos, n = [], 0, 0
        for m in found:
            if m.start() > pos:
                parts.append(json.dumps(template[pos:m.start()]))
            pos = m.end()
            flags, width, prec, typ = m.group(2), m.group(3) or "", m.group(4), m.group(5)
            if typ == "%":
                parts.append('"%"')
                continue
            value = values[n]
            n += 1
            if " " in flags:
                raise self.error(node, f"{m.group(0)!r}: the ' ' flag is not supported in browser code")
            left = "-" in flags
            if typ in ("s", "r"):
                js = f"$py.{'str' if typ == 's' else 'repr'}({value})"
                if prec:
                    js += f".slice(0, {int(prec)})"
                if width:
                    js = f"$py.format({js}, {json.dumps(('<' if left else '>') + width)})"
                parts.append(js)
                continue
            if typ in ("i", "u"):
                typ = "d"
            if typ not in ("d", "f", "F", "e", "E", "x", "X", "o"):
                raise self.error(node, f"{m.group(0)!r}: the {typ!r} conversion is not supported in browser code")
            if typ in ("d", "x", "X", "o") and prec:
                raise self.error(node, f"{m.group(0)!r}: a precision with {typ!r} is not supported in browser code")
            spec = ("<" if left and width else "") + ("+" if "+" in flags else "") + \
                ("#" if "#" in flags and typ in "xXo" else "") + \
                ("0" if "0" in flags and not left and width and typ not in "eE" else "") + width + \
                ("." + (prec or "0") if prec is not None and typ in "fFeE" else ".6" if typ in "fFeE" else "") + typ
            parts.append(self.format_js(node, value, spec))
        if pos < len(template):
            parts.append(json.dumps(template[pos:]))
        js = "(" + " + ".join(parts) + ")"
        return js if wrap is None else f"(($t) => {js})({wrap})"

    def x_List(self, node, scope):
        return "[" + ", ".join(self.elt(e, scope) for e in node.elts) + "]"

    x_Tuple = x_List

    def elt(self, e, scope):
        if isinstance(e, ast.Starred):
            return f"...$py.iter({self.expr(e.value, scope)})"
        return self.expr(e, scope)

    def x_Set(self, node, scope):
        return "$py.set([" + ", ".join(self.elt(e, scope) for e in node.elts) + "])"

    def x_Dict(self, node, scope):
        items = []
        for k, v in zip(node.keys, node.values):
            if k is None:
                items.append(f"...{self.expr(v, scope)}")
            elif isinstance(k, ast.Constant) and isinstance(k.value, str):
                items.append(f"{json.dumps(k.value)}: {self.expr(v, scope)}")
            else:
                items.append(f"[{self.expr(k, scope)}]: {self.expr(v, scope)}")
        return "{" + ", ".join(items) + "}"

    def x_Attribute(self, node, scope):
        v = node.value
        if isinstance(v, ast.Name) and v.id in self.ctx.math_names and scope.lookup(v.id) == "browser_global":
            if node.attr not in MATH:
                raise self.error(node, f"math.{node.attr} isn't available in browser code "
                                       f"(available: {', '.join(sorted(MATH))})")
            return MATH[node.attr]
        return f"{self.expr(node.value, scope)}.{node.attr}"

    def x_Subscript(self, node, scope):
        base = self.expr(node.value, scope)
        sl = node.slice
        if isinstance(sl, ast.Slice):
            parts = [self.expr(p, scope) if p is not None else "null" for p in (sl.lower, sl.upper, sl.step)]
            return f"$py.slice({base}, {', '.join(parts)})"
        return f"$py.at({base}, {self.expr(sl, scope)})"

    def x_IfExp(self, node, scope):
        return f"({self.test(node.test, scope)} ? {self.expr(node.body, scope)} : {self.expr(node.orelse, scope)})"

    def x_UnaryOp(self, node, scope):
        if isinstance(node.op, ast.Not):
            return f"!{self.test(node.operand, scope)}"
        op = {ast.USub: "-", ast.UAdd: "+", ast.Invert: "~"}[type(node.op)]
        return f"({op}{self.expr(node.operand, scope)})"

    def x_BinOp(self, node, scope):
        return self.binop(node.op, node.left, node.right, scope)

    def binop(self, op, lnode, rnode, scope, ljs=None):
        a = ljs if ljs is not None else self.expr(lnode, scope)
        b = self.expr(rnode, scope)
        num_l = _is_num(lnode)
        num_r = _is_num(rnode)
        if isinstance(op, ast.Add):
            if (_is_numeric(lnode) and _is_numeric(rnode)) or (_is_str(lnode) and _is_str(rnode)):
                return f"({a} + {b})"
            return f"$py.add({a}, {b})"
        if isinstance(op, ast.Sub):
            if _is_set(lnode) or _is_set(rnode):          # set difference (a set written here: {..} or set(..))
                return f"(($a, $b) => new Set([...$a].filter(($x) => !$b.has($x))))({a}, {b})"
            return f"({a} - {b})"
        if isinstance(op, ast.Mult):
            if num_l and num_r:
                return f"({a} * {b})"
            return f"$py.mul({a}, {b})"
        if isinstance(op, ast.Div):
            return f"$py.div({a}, {b})" if not num_r else f"({a} / {b})"
        if isinstance(op, ast.FloorDiv):
            return f"$py.floordiv({a}, {b})"
        if isinstance(op, ast.Mod):
            if isinstance(lnode, ast.Constant) and isinstance(lnode.value, str) and ljs is None:
                js = self.percent_js(lnode, lnode.value, rnode, scope)
                if js is not None:
                    return js
            return f"$py.mod({a}, {b})"
        if isinstance(op, ast.Pow):
            if _int_const(lnode) is not None and _int_const(rnode) is not None and _int_const(rnode) >= 0:
                # As for a literal: a whole number the browser can't hold is an error, not a rounded value.
                if _int_const(rnode) > 2048 and abs(_int_const(lnode)) > 1 \
                        or abs(_int_const(lnode) ** min(_int_const(rnode), 2048)) > 2 ** 53:
                    raise self.error(lnode, "integers beyond 2**53 cannot be represented exactly in the browser")
            return f"({a} ** {b})"
        if isinstance(op, ast.LShift):       # JavaScript's << and >> work on 32 bits; Python's don't
            return f"({a} * 2 ** {b})"
        if isinstance(op, ast.RShift):
            return f"Math.floor({a} / 2 ** {b})"
        bit = {ast.BitAnd: "&", ast.BitOr: "|", ast.BitXor: "^"}
        if type(op) in bit:
            sym = bit[type(op)]
            if num_l or num_r:
                return f"({a} {sym} {b})"
            # The operands may be sets (or, for |, dicts): decided where the code runs.
            sets = {"|": "new Set([...$a, ...$b])",
                    "&": "new Set([...$a].filter(($x) => $b.has($x)))",
                    "^": "new Set([...$a].filter(($x) => !$b.has($x)).concat([...$b].filter(($x) => !$a.has($x))))"}
            dicts = '$py.isinstance($a, ["dict"]) ? {...$a, ...$b} : ' if sym == "|" else ""
            return f"(($a, $b) => $a instanceof Set ? {sets[sym]} : {dicts}$a {sym} $b)({a}, {b})"
        raise self.error(lnode, f"operator {type(op).__name__} is not supported in browser code")

    def x_BoolOp(self, node, scope):
        if all(self.is_bool(v, scope) for v in node.values):
            js_op = " && " if isinstance(node.op, ast.And) else " || "
            return "(" + js_op.join(self.expr(v, scope) for v in node.values) + ")"
        if self._calls_server(node, scope):
            raise self.error(node, "server calls inside `and`/`or` are not supported; "
                                   "assign the result to a variable first")
        helper = "$py.and" if isinstance(node.op, ast.And) else "$py.or"
        out = self.expr(node.values[-1], scope)
        for v in reversed(node.values[:-1]):
            out = f"{helper}({self.expr(v, scope)}, () => {out})"
        return out

    def x_Compare(self, node, scope):
        if len(node.ops) == 1:
            return self.compare(node.ops[0], node.left, node.comparators[0], scope)
        # A chain (``a < b < c``) uses each middle operand twice, and Python evaluates it once. A name or
        # a literal can be repeated; anything else (a call, a server call, ``random()``) is kept in a
        # parameter of an arrow function, assigned where Python evaluates it: order and short-circuit hold.
        self.fn_stack.append(_Fn(self.fn_stack[-1].name if self.fn_stack else "<expr>"))
        try:
            parts, temps = [], []
            left, left_js = node.left, self.expr(node.left, scope)
            for i, (op, right) in enumerate(zip(node.ops, node.comparators)):
                right_js = self.expr(right, scope)
                again = right_js
                if i < len(node.ops) - 1 and not _repeatable(right):
                    again = self.tmp()
                    temps.append(again)
                    right_js = f"({again} = {right_js})"
                parts.append(self.compare(op, left, right, scope, left_js, right_js))
                left, left_js = right, again
        finally:
            fn = self.fn_stack.pop()
        js = "(" + " && ".join(parts) + ")"
        if not temps:
            if fn.is_async:
                self.mark_async()
            return js
        if fn.is_async:      # an operand awaits (a server call): the arrow has to be async too
            self.mark_async()
            return f"(await (async ({', '.join(temps)}) => {js})())"
        return f"(({', '.join(temps)}) => {js})()"

    def compare(self, op, lnode, rnode, scope, a=None, b=None):
        a = self.expr(lnode, scope) if a is None else a
        b = self.expr(rnode, scope) if b is None else b
        none_l = isinstance(lnode, ast.Constant) and lnode.value is None
        none_r = isinstance(rnode, ast.Constant) and rnode.value is None
        if isinstance(op, (ast.Is, ast.IsNot)):
            if none_l or none_r:
                return f"({a} {'==' if isinstance(op, ast.Is) else '!='} {b})"
            return f"({a} {'===' if isinstance(op, ast.Is) else '!=='} {b})"
        if isinstance(op, (ast.Eq, ast.NotEq)):
            prim = _is_prim(lnode) or _is_prim(rnode)
            for lit, other in ((lnode, b), (rnode, a)):
                if isinstance(lit, ast.Constant) and isinstance(lit.value, bool):
                    # In Python True == 1 and False == 0; in JavaScript true === 1 is false.
                    num, js_lit = int(lit.value), "true" if lit.value else "false"
                    test = f'(($v) => typeof $v === "number" ? $v === {num} : $v === {js_lit})({other})'
                    return test if isinstance(op, ast.Eq) else "!" + test
            if none_l or none_r:
                return f"({a} {'==' if isinstance(op, ast.Eq) else '!='} {b})"
            if prim:
                return f"({a} {'===' if isinstance(op, ast.Eq) else '!=='} {b})"
            return f"$py.eq({a}, {b})" if isinstance(op, ast.Eq) else f"!$py.eq({a}, {b})"
        if isinstance(op, ast.In):
            return f"$py.contains({b}, {a})"
        if isinstance(op, ast.NotIn):
            return f"!$py.contains({b}, {a})"
        sym = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}[type(op)]
        if isinstance(lnode, (ast.List, ast.Tuple)) or isinstance(rnode, (ast.List, ast.Tuple)):
            return f"($py.cmp({a}, {b}) {sym} 0)"
        return f"({a} {sym} {b})"

    def is_bool(self, node, scope):
        if isinstance(node, ast.Compare):
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, bool):
            return True
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return True
        if isinstance(node, ast.BoolOp):
            return all(self.is_bool(v, scope) for v in node.values)
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in BOOL_CALLS:
                return True
            if isinstance(f, ast.Attribute) and f.attr in BOOL_METHODS:
                return True
        return False

    def test(self, node, scope):
        """Translate ``node`` for use as a condition (Python truthiness)."""
        if isinstance(node, ast.BoolOp):
            js_op = " && " if isinstance(node.op, ast.And) else " || "
            return "(" + js_op.join(self.test(v, scope) for v in node.values) + ")"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return f"!{self.test(node.operand, scope)}"
        js = self.expr(node, scope)
        return js if self.is_bool(node, scope) else f"$py.truth({js})"

    def x_Lambda(self, node, scope):
        args = node.args
        # `lambda n=n: go(n)` captures the value now (the usual Python idiom in loops). As a
        # parameter it would be replaced by the event an event handler is called with, so the
        # value is bound around the function instead.
        first = len(args.args) - len(args.defaults)
        captured = [a for i, a in enumerate(args.args) if i >= first
                    and isinstance(args.defaults[i - first], ast.Name) and args.defaults[i - first].id == a.arg]
        outer = []
        if captured:
            outer = [self.expr(args.defaults[args.args.index(a) - first], scope) for a in captured]
            kept = [(a, args.defaults[i - first] if i >= first else None)
                    for i, a in enumerate(args.args) if a not in captured]
            args = ast.arguments(posonlyargs=[], args=[a for a, _d in kept], vararg=args.vararg,
                                 kwonlyargs=args.kwonlyargs, kw_defaults=args.kw_defaults, kwarg=args.kwarg,
                                 defaults=[d for _a, d in kept if d is not None])
            scope = scope.child({a.arg: VALUE for a in captured}, kind="function")
        params, inner = self.params(args, scope)
        self.fn_stack.append(_Fn("<lambda>"))
        try:
            body = self.expr(node.body, inner)
        finally:
            fn = self.fn_stack.pop()
        prefix = "async " if fn.is_async else ""
        js = f"({prefix}({', '.join(params)}) => ({body}))"
        if captured:
            names = ", ".join(jsname(a.arg) for a in captured)
            js = f"(({names}) => {js})({', '.join(outer)})"
        return js

    def params(self, args, scope):
        if args.vararg or args.kwarg or args.kwonlyargs or getattr(args, "posonlyargs", []):
            raise self.error(args, "*args, **kwargs and keyword-only parameters are not supported in browser code")
        names = {}
        out = []
        defaults = [None] * (len(args.args) - len(args.defaults)) + list(args.defaults)
        for a, d in zip(args.args, defaults):
            names[a.arg] = VALUE
            out.append(jsname(a.arg) + (f" = {self.expr(d, scope)}" if d is not None else ""))
        return out, scope.child(names, kind="function")

    def x_Await(self, node, scope):
        self.mark_async()
        return f"(await {self.expr(node.value, scope)})"

    def x_NamedExpr(self, node, scope):
        raise self.error(node, "the walrus operator is not supported in browser code")

    def x_Starred(self, node, scope):
        raise self.error(node, "starred expressions are only supported inside list/tuple literals and calls")

    # comprehensions --------------------------------------------------
    def comp(self, node, scope, elt_fn, wrap, flat=False):
        for g in node.generators:
            if g.is_async:
                raise self.error(node, "async comprehensions are not supported")
        return wrap(self._gen(node.generators, 0, scope, elt_fn, flat))

    def _gen(self, gens, i, scope, elt_fn, flat=False):
        g = gens[i]
        it = self.expr(g.iter, scope)
        inner = scope.child({n: VALUE for n in _target_names(g.target)})
        target = self.target_pattern(g.target)
        seq = f"$py.iter({it})"
        for cond in g.ifs:
            seq = f"{seq}.filter(({target}) => {self.test(cond, inner)})"
        if i == len(gens) - 1:
            elt = elt_fn(inner)
            if flat:        # Python 3.15: [*row for row in rows] / {**d for d in ds}
                return f"{seq}.flatMap(({target}) => [...{elt}])"
            if elt == target and seq != f"$py.iter({it})":
                return seq
            return f"{seq}.map(({target}) => ({elt}))"
        return f"{seq}.flatMap(({target}) => {self._gen(gens, i + 1, inner, elt_fn, flat)})"

    def _starred_elt(self, node):
        return isinstance(node.elt, ast.Starred)

    def x_ListComp(self, node, scope):
        if self._starred_elt(node):
            return self.comp(node, scope, lambda s: f"$py.iter({self.expr(node.elt.value, s)})", lambda s: s, flat=True)
        return self.comp(node, scope, lambda s: self.expr(node.elt, s), lambda s: s)

    x_GeneratorExp = x_ListComp

    def x_SetComp(self, node, scope):
        if self._starred_elt(node):
            return self.comp(node, scope, lambda s: f"$py.iter({self.expr(node.elt.value, s)})",
                             lambda s: f"$py.set({s})", flat=True)
        return self.comp(node, scope, lambda s: self.expr(node.elt, s), lambda s: f"$py.set({s})")

    def x_DictComp(self, node, scope):
        if node.value is None:      # {**d for d in ds}: later keys win, as in Python
            return self.comp(node, scope, lambda s: f"Object.entries({self.expr(node.key, s)})",
                             lambda s: f"Object.fromEntries({s})", flat=True)
        return self.comp(node, scope,
                         lambda s: f"[{self.expr(node.key, s)}, {self.expr(node.value, s)}]",
                         lambda s: f"Object.fromEntries({s})")

    def target_pattern(self, t):
        if isinstance(t, ast.Name):
            return jsname(t.id)
        if isinstance(t, (ast.Tuple, ast.List)):
            return "[" + ", ".join(self.target_pattern(e) for e in t.elts) + "]"
        raise self.error(t, "only names and tuples can be loop targets in browser code")

    # calls -------------------------------------------------------------
    def args(self, node, scope):
        out = []
        for a in node.args:
            if isinstance(a, ast.Starred):
                out.append(f"...$py.iter({self.expr(a.value, scope)})")
            else:
                out.append(self.expr(a, scope))
        return out

    def kwargs_obj(self, node, scope):
        if not node.keywords:
            return None
        items = []
        for k in node.keywords:
            if k.arg is None:
                items.append(f"...{self.expr(k.value, scope)}")
            else:
                items.append(f"{json.dumps(k.arg)}: {self.expr(k.value, scope)}")
        return "$py.kw({" + ", ".join(items) + "})"

    def x_Call(self, node, scope):
        f = node.func
        if isinstance(f, ast.Name):
            kind = scope.lookup(f.id)
            if kind == SERVER:
                return self.server_call(node, scope)
            if kind == COMPONENT:
                raise self.error(node, f"components are used as tags: <{f.id} ... />, not called")
            if kind is None and f.id == "isinstance" and len(node.args) == 2:
                types = node.args[1].elts if isinstance(node.args[1], ast.Tuple) else [node.args[1]]
                names = []
                for t in types:
                    if not (isinstance(t, ast.Name) and t.id in ("str", "int", "float", "bool", "list",
                                                                "dict", "set", "tuple", "type")):
                        raise self.error(node, "isinstance() in browser code supports builtin types only")
                    names.append(t.id)
                return f"$py.isinstance({self.expr(node.args[0], scope)}, {json.dumps(names)})"
            if kind is None and f.id == "format" and len(node.args) == 2 and not node.keywords \
                    and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str):
                return self.format_js(node, self.expr(node.args[0], scope), node.args[1].value)
            if kind is None and f.id in BUILTINS:
                args = self.args(node, scope)
                kw = self.kwargs_obj(node, scope)
                if kw:
                    args.append(kw)
                return f"$py.{f.id}({', '.join(args)})"
            if kind == HELPER:
                self.compile_helper(f.id, f)
                call = self.positional_call(node, scope, jsname(f.id), self._params_of(self.ctx.helpers[f.id]))
                if self.ctx.helper_async.get(f.id):
                    self.mark_async()
                    return f"(await {call})"
                return call
            if kind == HANDLER:
                fn_node = scope.lookup("$fn:" + f.id)
                params = self._params_of(fn_node) if isinstance(fn_node, ast.AST) else None
                call = self.positional_call(node, scope, jsname(f.id), params)
                if isinstance(fn_node, ast.AST) and getattr(fn_node, "_pyweb_will_be_async", False):
                    self.mark_async()
                    return f"(await {call})"
                return call
            callee = self.expr(f, scope)
            if f.id in self.ctx.npm_bindings and kind == "browser_global":
                # npm exports: classes are constructed, keyword arguments become an options object.
                return self.js_call("$py.call", [callee], node, scope)
            if node.keywords:
                raise self.error(node, f"keyword arguments are not supported when calling {f.id!r} from browser code")
            if f.id in JS_CONSTRUCTORS and kind in ("browser_global", None) and callee == f.id:
                return f"new {callee}({', '.join(self.args(node, scope))})"
            return f"{callee}({', '.join(self.args(node, scope))})"
        if isinstance(f, ast.Attribute):
            self.expr(f.value, scope)  # surfaces server-only names before other errors
            root = _root_name(f.value)
            root_kind = scope.lookup(root) if root else None
            js_root = root_kind in ("browser_global",) or (root_kind is None and root in JS_GLOBALS)
            if f.attr == "format" and isinstance(f.value, ast.Constant) and isinstance(f.value.value, str):
                js = self.str_format_js(node, f.value.value, scope)
                if js is not None:
                    return js
            if f.attr in PY_METHODS and not js_root:
                args = self.args(node, scope)
                kw = self.kwargs_obj(node, scope)
                if kw:
                    args.append(kw)
                argstr = "".join(", " + a for a in args)
                path = self.state_path(f.value, scope)
                if path is not None and f.attr in MUTATING:
                    sig, keys = path
                    return f"$py.mut({sig}, [{', '.join(keys)}], ($v) => $py.m($v, {json.dumps(f.attr)}{argstr}))"
                return f"$py.m({self.expr(f.value, scope)}, {json.dumps(f.attr)}{argstr})"
            if root in self.ctx.npm_bindings and root_kind == "browser_global":
                return self.js_call("$py.callm", [self.expr(f.value, scope), json.dumps(f.attr)], node, scope)
            if f.attr in INLINE_STR_METHODS and not js_root and not node.keywords \
                    and len(node.args) == INLINE_STR_METHODS[f.attr][0] \
                    and not any(isinstance(arg, ast.Starred) for arg in node.args):
                args = ", ".join(["$o"] + [f"$a{i}" for i in range(len(node.args))])
                given = ", ".join([self.expr(f.value, scope)] + self.args(node, scope))
                own = f"$o.{f.attr}({args.partition(', ')[2]})"
                return (f"(({args}) => typeof $o === \"string\" ? {INLINE_STR_METHODS[f.attr][1]}({args}) "
                        f": {own})({given})")
            if f.attr in UNSUPPORTED_METHODS and not js_root:
                raise self.error(node, f".{f.attr}() is not supported in browser code "
                                       "(see docs/07-browser-python.md for the methods that are)")
            if node.keywords:
                raise self.error(node, f"keyword arguments are not supported for .{f.attr}() in browser code")
            return f"{self.expr(f, scope)}({', '.join(self.args(node, scope))})"
        if node.keywords:
            raise self.error(node, "keyword arguments are not supported here in browser code")
        return f"{self.expr(f, scope)}({', '.join(self.args(node, scope))})"

    def js_call(self, helper, head, node, scope):
        """``helper(head..., [args], options)`` for calls into JavaScript libraries."""
        options = ""
        if node.keywords:
            if any(k.arg is None for k in node.keywords):
                raise self.error(node, "**kwargs is not supported in browser code")
            fields = ", ".join(f"{json.dumps(k.arg)}: {self.expr(k.value, scope)}" for k in node.keywords)
            options = f", {{{fields}}}"
        return f"{helper}({', '.join(head)}, [{', '.join(self.args(node, scope))}]{options})"

    def _params_of(self, fn_node):
        if fn_node is None:
            return None
        a = fn_node.args
        return [p.arg for p in a.args]

    def positional_call(self, node, scope, callee, params):
        args = self.args(node, scope)
        if node.keywords:
            if params is None:
                raise self.error(node, f"keyword arguments are not supported when calling {callee!r}")
            slots = list(args) + ["undefined"] * (len(params) - len(args))
            for k in node.keywords:
                if k.arg is None or k.arg not in params:
                    from .errors import did_you_mean
                    raise self.error(node, f"{callee}() got an unexpected keyword argument {k.arg!r}"
                                           f"{did_you_mean(k.arg or '', params)}")
                slots[params.index(k.arg)] = self.expr(k.value, scope)
            while slots and slots[-1] == "undefined":
                slots.pop()
            args = slots
        return f"{callee}({', '.join(args)})"

    def server_call(self, node, scope):
        name = node.func.id
        params = self.ctx.server_fns[name]
        if any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords):
            raise self.error(node, f"*args/**kwargs are not supported when calling server function {name!r}")
        if len(node.args) > len(params):
            raise self.error(node, f"{name}() takes {len(params)} arguments but {len(node.args)} were given")
        fields = []
        for p, a in zip(params, node.args):
            fields.append(f"{json.dumps(p)}: {self.expr(a, scope)}")
        for k in node.keywords:
            if k.arg not in params:
                from .errors import did_you_mean
                raise self.error(node, f"{name}() got an unexpected keyword argument {k.arg!r}"
                                       f"{did_you_mean(k.arg, params)}")
            fields.append(f"{json.dumps(k.arg)}: {self.expr(k.value, scope)}")
        caller = self.fn_stack[-1].name if self.fn_stack else "<expr>"
        self.ctx.rpc_calls.setdefault(name, set()).add(caller)
        if name in self.ctx.stream_fns:
            # Calling a streaming function starts nothing yet: `async for` reads it, `.cancel()` stops it.
            return f"$rpc.stream({json.dumps(name)}, {{{', '.join(fields)}}})"
        self.mark_async()
        return f"(await $rpc({json.dumps(name)}, {{{', '.join(fields)}}}))"

    def _calls_server(self, node, scope):
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) \
                    and scope.lookup(sub.func.id) == SERVER:
                return True
        return False

    def state_path(self, node, scope):
        """``todos[i]["done"]`` rooted at a signal → (signal_js, [key_js...])."""
        keys = []
        cur = node
        while True:
            if isinstance(cur, ast.Name):
                if scope.lookup(cur.id) == SIGNAL:
                    return jsname(cur.id), list(reversed(keys))
                return None
            if isinstance(cur, ast.Subscript):
                if isinstance(cur.slice, ast.Slice):
                    return None
                keys.append(self.expr(cur.slice, scope))
                cur = cur.value
            elif isinstance(cur, ast.Attribute):
                keys.append(json.dumps(cur.attr))
                cur = cur.value
            else:
                return None

    # -------------------------------------------------------- statements
    def block(self, stmts, scope, ind):
        out = []
        for s in stmts:
            out.extend(self.stmt(s, scope, ind))
        return out

    def stmt(self, node, scope, ind):
        m = getattr(self, "s_" + type(node).__name__, None)
        if m is None:
            raise self.error(node, f"{type(node).__name__} statements are not supported in browser code")
        return m(node, scope, ind)

    def s_Expr(self, node, scope, ind):
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return []  # docstring
        if _is_ui_placeholder(node):
            return []
        return [f"{ind}{self.expr(node.value, scope)};"]

    def s_Pass(self, node, scope, ind):
        return []

    def s_Break(self, node, scope, ind):
        return [f"{ind}break;"]

    def s_Continue(self, node, scope, ind):
        return [f"{ind}continue;"]

    def s_Global(self, node, scope, ind):
        return []

    s_Nonlocal = s_Global

    def s_Return(self, node, scope, ind):
        if node.value is None:
            return [f"{ind}return;"]
        return [f"{ind}return {self.expr(node.value, scope)};"]

    def s_If(self, node, scope, ind):
        out = [f"{ind}if ({self.test(node.test, scope)}) {{"]
        out += self.block(node.body, scope, ind + "  ")
        orelse = node.orelse
        while len(orelse) == 1 and isinstance(orelse[0], ast.If):
            nxt = orelse[0]
            out.append(f"{ind}}} else if ({self.test(nxt.test, scope)}) {{")
            out += self.block(nxt.body, scope, ind + "  ")
            orelse = nxt.orelse
        if orelse:
            out.append(f"{ind}}} else {{")
            out += self.block(orelse, scope, ind + "  ")
        out.append(f"{ind}}}")
        return out

    def s_While(self, node, scope, ind):
        if node.orelse:
            raise self.error(node, "while/else is not supported in browser code")
        out = [f"{ind}while ({self.test(node.test, scope)}) {{"]
        out += self.block(node.body, scope, ind + "  ")
        out.append(f"{ind}}}")
        return out

    def _streams(self, node, scope):
        return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
            and scope.lookup(node.func.id) == SERVER and node.func.id in self.ctx.stream_fns

    def s_AsyncFor(self, node, scope, ind):
        if node.orelse:
            raise self.error(node, "async for/else is not supported in browser code")
        for n in _target_names(node.target):
            self.ensure_assignable(n, scope, node)
        self.mark_async()
        it = self.expr(node.iter, scope)
        out = [f"{ind}for await ({self.target_pattern(node.target)} of $py.aiter({it})) {{"]
        out += self.block(node.body, scope, ind + "  ")
        out.append(f"{ind}}}")
        return out

    def s_For(self, node, scope, ind):
        if node.orelse:
            raise self.error(node, "for/else is not supported in browser code")
        if self._streams(node.iter, scope):
            raise self.error(node, f"{node.iter.func.id}() streams its results: read it with "
                                   f"`async for ... in {node.iter.func.id}(...)` in an `async def` handler")
        for n in _target_names(node.target):
            self.ensure_assignable(n, scope, node)
        it = self.expr(node.iter, scope)
        out = [f"{ind}for ({self.target_pattern(node.target)} of $py.iter({it})) {{"]
        out += self.block(node.body, scope, ind + "  ")
        out.append(f"{ind}}}")
        return out

    def ensure_assignable(self, name, scope, node):
        kind = scope.lookup(name)
        if kind in (COMPUTED, CONST, PROP, MODCONST):
            raise self.error(node, f"cannot assign to {name!r}: it is derived/read-only here")
        if kind in (SERVER, HELPER, COMPONENT, SERVER_ONLY):
            raise self.error(node, f"cannot assign to {name!r} in browser code")

    def s_Assign(self, node, scope, ind):
        value = self.expr(node.value, scope)
        if len(node.targets) == 1:
            return self.assign(node.targets[0], value, scope, ind, node)
        t = self.tmp()
        out = [f"{ind}{{ const {t} = {value};"]
        for tgt in node.targets:
            out += self.assign(tgt, t, scope, ind + "  ", node)
        out.append(f"{ind}}}")
        return out

    def s_AnnAssign(self, node, scope, ind):
        if node.value is None:
            return []
        return self.assign(node.target, self.expr(node.value, scope), scope, ind, node)

    def assign(self, target, value, scope, ind, node):
        if isinstance(target, ast.Name):
            self.ensure_assignable(target.id, scope, node)
            kind = scope.lookup(target.id)
            js = jsname(target.id)
            if kind == SIGNAL:
                return [f"{ind}{js}({value});"]
            return [f"{ind}{js} = {value};"]
        if isinstance(target, (ast.Tuple, ast.List)):
            t = self.tmp()
            out = [f"{ind}{{ const {t} = $py.list({value});"]
            if any(isinstance(e, ast.Starred) for e in target.elts):
                raise self.error(node, "starred assignment is not supported in browser code")
            out.append(f"{ind}  if ({t}.length !== {len(target.elts)}) throw $py.error(\"ValueError\", "
                       f"\"expected {len(target.elts)} values to unpack\");")
            for i, e in enumerate(target.elts):
                out += self.assign(e, f"{t}[{i}]", scope, ind + "  ", node)
            out.append(f"{ind}}}")
            return out
        if isinstance(target, (ast.Subscript, ast.Attribute)):
            path = self.state_path(target, scope)
            if path is not None:
                sig, keys = path
                return [f"{ind}$py.setp({sig}, [{', '.join(keys)}], {value});"]
            if isinstance(target, ast.Subscript):
                if isinstance(target.slice, ast.Slice):
                    raise self.error(node, "slice assignment is not supported in browser code")
                return [f"{ind}$py.setitem({self.expr(target.value, scope)}, "
                        f"{self.expr(target.slice, scope)}, {value});"]
            return [f"{ind}{self.expr(target.value, scope)}.{target.attr} = {value};"]
        raise self.error(node, f"cannot assign to {type(target).__name__} in browser code")

    def s_AugAssign(self, node, scope, ind):
        t = node.target
        if isinstance(t, ast.Name):
            self.ensure_assignable(t.id, scope, node)
            js = jsname(t.id)
            kind = scope.lookup(t.id)
            cur = f"{js}()" if kind == SIGNAL else js
            new = self.binop(node.op, t, node.value, scope, ljs=cur)
            if kind == SIGNAL:
                return [f"{ind}{js}({_strip_parens(new)});"]
            return [f"{ind}{js} = {_strip_parens(new)};"]
        path = self.state_path(t, scope)
        if path is not None:
            sig, keys = path
            k = self.tmp("k")
            new = self.binop(node.op, t, node.value, scope, ljs=f"$py.getp({sig}.peek(), {k})")
            return [f"{ind}{{ const {k} = [{', '.join(keys)}]; $py.setp({sig}, {k}, {new}); }}"]
        if isinstance(t, ast.Subscript):
            obj, key = self.tmp("o"), self.tmp("k")
            new = self.binop(node.op, t, node.value, scope, ljs=f"$py.at({obj}, {key})")
            return [f"{ind}{{ const {obj} = {self.expr(t.value, scope)}, {key} = {self.expr(t.slice, scope)}; "
                    f"$py.setitem({obj}, {key}, {new}); }}"]
        if isinstance(t, ast.Attribute):
            obj = self.tmp("o")
            new = self.binop(node.op, t, node.value, scope, ljs=f"{obj}.{t.attr}")
            return [f"{ind}{{ const {obj} = {self.expr(t.value, scope)}; {obj}.{t.attr} = {new}; }}"]
        raise self.error(node, "unsupported augmented assignment target")

    def s_Delete(self, node, scope, ind):
        out = []
        for t in node.targets:
            path = self.state_path(t, scope) if isinstance(t, (ast.Subscript, ast.Attribute)) else None
            if path is not None and path[1]:
                sig, keys = path
                out.append(f"{ind}$py.delp({sig}, [{', '.join(keys)}]);")
            elif isinstance(t, ast.Subscript) and not isinstance(t.slice, ast.Slice):
                out.append(f"{ind}$py.delitem({self.expr(t.value, scope)}, {self.expr(t.slice, scope)});")
            else:
                raise self.error(node, "only `del x[key]` is supported in browser code")
        return out

    def s_Raise(self, node, scope, ind):
        if node.exc is None:
            return [f"{ind}throw $err;"]
        exc = node.exc
        if isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) \
                and scope.lookup(exc.func.id) is None and exc.func.id[:1].isupper():
            msg = self.expr(exc.args[0], scope) if exc.args else "null"
            return [f"{ind}throw $py.error({json.dumps(exc.func.id)}, {msg});"]
        if isinstance(exc, ast.Name) and scope.lookup(exc.id) is None and exc.id[:1].isupper():
            return [f"{ind}throw $py.error({json.dumps(exc.id)}, null);"]
        return [f"{ind}throw {self.expr(exc, scope)};"]

    def s_Assert(self, node, scope, ind):
        msg = self.expr(node.msg, scope) if node.msg is not None else "null"
        return [f"{ind}if (!{self.test(node.test, scope)}) throw $py.error(\"AssertionError\", {msg});"]

    def s_Try(self, node, scope, ind):
        if node.orelse:
            raise self.error(node, "try/else is not supported in browser code")
        out = [f"{ind}try {{"]
        out += self.block(node.body, scope, ind + "  ")
        if node.handlers:
            out.append(f"{ind}}} catch ($err) {{")
            first = True
            for h in node.handlers:
                types = _exc_names(h.type)
                if types is None:
                    raise self.error(h, "except clauses must name exception classes")
                cond = "true" if not types else f"$py.exc($err, {json.dumps(types)})"
                kw = "if" if first else "} else if"
                out.append(f"{ind}  {kw} ({cond}) {{")
                if h.name:
                    self.ensure_assignable(h.name, scope, h)
                    out.append(f"{ind}    {jsname(h.name)} = $err;")
                out += self.block(h.body, scope, ind + "    ")
                first = False
            out.append(f"{ind}  }} else {{ throw $err; }}")
        if node.finalbody:
            out.append(f"{ind}}} finally {{")
            out += self.block(node.finalbody, scope, ind + "  ")
        out.append(f"{ind}}}")
        return out

    def s_FunctionDef(self, node, scope, ind):
        return self.function(node, scope, ind).splitlines()

    s_AsyncFunctionDef = s_FunctionDef

    def s_With(self, node, scope, ind):
        raise self.error(node, "`with` is not supported in browser code")

    def s_Import(self, node, scope, ind):
        raise self.error(node, "imports inside browser code are not supported; import at module level")

    s_ImportFrom = s_Import

    def s_ClassDef(self, node, scope, ind):
        raise self.error(node, "classes are not supported in browser code")

    # --------------------------------------------------------- functions
    def function(self, node, scope, ind="", name=None):
        """Translate a ``def`` to a JS function declaration."""
        if node.decorator_list:
            raise self.error(node, f"decorators are not supported on browser function {node.name!r}")
        params, inner = self.params(node.args, scope)
        local_names = _local_names(node) - {a.arg for a in node.args.args}
        for n in sorted(local_names):
            kind = scope.lookup(n)
            if kind in (SIGNAL,):
                continue  # PyWeb rule: page state is shared with handlers
            if kind in (COMPUTED, CONST, PROP, MODCONST):
                raise self.error(node, f"{node.name}() assigns to {n!r}, which is derived/read-only")
            inner.names[n] = VALUE
        for sub in node.body:
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner.names[sub.name] = HANDLER
                inner.names["$fn:" + sub.name] = sub
        fn = _Fn(node.name)
        self.fn_stack.append(fn)
        try:
            body = self.block(node.body, inner, ind + "  ")
        finally:
            self.fn_stack.pop()
        decl = [n for n in sorted(local_names) if inner.names.get(n) == VALUE
                and not any(isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == n
                            for s in node.body)]
        is_async = fn.is_async or isinstance(node, ast.AsyncFunctionDef) \
            or getattr(node, "_pyweb_will_be_async", False)
        head = f"{ind}{'async ' if is_async else ''}function {jsname(name or node.name)}({', '.join(params)}) {{"
        lines = [head]
        if decl:
            lines.append(f"{ind}  let {', '.join(jsname(d) for d in decl)};")
        lines += body
        lines.append(f"{ind}}}")
        node._pyweb_async = is_async
        return "\n".join(lines)

    def compile_helper(self, name, at_node):
        if name in self.ctx.helper_js:
            return
        fn = self.ctx.helpers[name]
        self.ctx.helper_js[name] = None  # in progress (recursion guard)
        try:
            saved = self.fn_stack
            self.fn_stack = []
            try:
                js = self.function(fn, self.ctx.module_scope())
            finally:
                self.fn_stack = saved
        except CompileError as exc:
            del self.ctx.helper_js[name]
            raise CompileError(
                f"{name}() is called from browser code but cannot run in the browser: {exc.msg}. "
                f"Mark it @server to run it on the server instead",
                exc.lineno or getattr(at_node, "lineno", None), self.ctx.filename) from None
        self.ctx.helper_js[name] = js
        self.ctx.helper_async[name] = getattr(fn, "_pyweb_async", False)
        self.ctx.used_helpers.append(name)


# ----------------------------------------------------------------- utils

def _is_num(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return True
    return isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and _is_num(node.operand)


_NUMERIC_CALLS = {"len", "int", "float", "abs", "round", "ord"}


def _is_numeric(node):
    """Provably a number (so JS ``+`` matches Python)."""
    if _is_num(node):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _NUMERIC_CALLS:
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Sub, ast.Div, ast.FloorDiv, ast.Pow)):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mult, ast.Mod)):
        return _is_numeric(node.left) and _is_numeric(node.right)
    return isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)) and _is_numeric(node.operand)


def _is_str(node):
    return (isinstance(node, ast.Constant) and isinstance(node.value, str)) or isinstance(node, ast.JoinedStr)


def _is_prim(node):
    return (isinstance(node, ast.Constant) and node.value is not None) or _is_num(node) or isinstance(node, ast.JoinedStr)


def _strip_parens(js):
    return js[1:-1] if js.startswith("(") and js.endswith(")") and _balanced(js[1:-1]) else js


def _balanced(s):
    depth = 0
    for c in s:
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _root_name(node):
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node.id if isinstance(node, ast.Name) else None


def _target_names(t):
    if isinstance(t, ast.Name):
        return [t.id]
    if isinstance(t, (ast.Tuple, ast.List)):
        out = []
        for e in t.elts:
            out += _target_names(e)
        return out
    return []


def _exc_names(t):
    if t is None:
        return []
    if isinstance(t, ast.Name):
        return [t.id]
    if isinstance(t, ast.Attribute):
        return [t.attr]
    if isinstance(t, ast.Tuple):
        out = []
        for e in t.elts:
            sub = _exc_names(e)
            if sub is None:
                return None
            out += sub
        return out
    return None


def _is_ui_placeholder(node):
    v = node.value if isinstance(node, ast.Expr) else None
    return (isinstance(v, ast.Call) and isinstance(v.func, ast.Name)
            and v.func.id == "__pyweb_ui__")


def _local_names(fn):
    """Names a function assigns (excluding nested function/lambda/comprehension scopes, and names it
    declares ``nonlocal``: those belong to the enclosing function, so they get no ``let`` here)."""
    out = set()
    outer = set()

    def visit(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Nonlocal):
                outer.update(child.names)
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.add(child.name)
                continue
            if isinstance(child, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                out.add(child.id)
            if isinstance(child, ast.ExceptHandler) and child.name:
                out.add(child.name)
            visit(child)

    for stmt in fn.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.add(stmt.name)
            continue
        if isinstance(stmt, ast.Name):
            continue
        tmp = ast.Module(body=[stmt], type_ignores=[])
        visit(tmp)
    return out - outer


def mark_async_handlers(handlers, scope):
    """Pre-pass: flag handlers that will compile to ``async`` functions.

    A handler is async if it awaits, calls a server function, or calls
    another async handler (fixpoint). Callers then ``await`` it.
    """
    is_async = {}
    for name, fn in handlers.items():
        direct = isinstance(fn, ast.AsyncFunctionDef)
        for sub in ast.walk(fn):
            if isinstance(sub, (ast.Await, ast.AsyncFor)):
                direct = True
            elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) \
                    and scope.lookup(sub.func.id) == SERVER:
                direct = True
        is_async[name] = direct
    changed = True
    while changed:
        changed = False
        for name, fn in handlers.items():
            if is_async[name]:
                continue
            for sub in ast.walk(fn):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) \
                        and is_async.get(sub.func.id):
                    is_async[name] = changed = True
                    break
    for name, fn in handlers.items():
        fn._pyweb_will_be_async = is_async[name]
    return is_async


def ui_placeholder(node):
    return _is_ui_placeholder(node)
