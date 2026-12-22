# Python in the browser

Event handlers, markup expressions, computed values and helpers that
browser code calls are compiled from Python to JavaScript. PyWeb
compiles a **defined subset** of Python, with Python's semantics where
JavaScript differs, and reports anything outside it as a compile error
with the file and line.

The translation is checked continuously by a differential test that
evaluates well over a hundred expressions in CPython and in the
compiled JavaScript and requires identical results, including which
exception is raised.

## Supported

**Expressions:** literals (int, float, str, bool, None, list, tuple,
dict, set), f-strings (with format specs such as `{x:.2f}`, `{n:,}`,
`{n:>8}`, `{n:08b}`, `{n:#x}`, `{x:.3e}`, `{v!r}`), `%` formatting
(`"%5.2f" % x`, `"%-10s|%05d" % (name, n)`), arithmetic (`+ - * / // %
**`, with Python's floor division and modulo signs), `<<` and `>>`
(not limited to 32 bits), `| & ^` on whole numbers and on sets, `-`
on sets, `|` on dicts, comparisons including chained ones (`0 < x < 10`),
`==` on lists and dicts (structural), `in`/`not in`, `is None`,
`and`/`or`/`not` with Python truthiness (empty list, dict and string are
false), conditional expressions, indexing with negative indices,
slicing with steps, list/dict/set comprehensions and generator
expressions (multiple `for`/`if` clauses), lambdas, unpacking in
literals (`[*a, *b]`, `{**d}`), `await`.

**Statements:** assignment (including tuple unpacking and chained
assignment), augmented assignment, `if`/`elif`/`else`, `for` (with
tuple targets), `while`, `break`, `continue`, `return`, `pass`,
`del x[k]`, `try`/`except`/`finally` (matching on exception class
names, `except X as e`), `raise`, `assert`, nested `def`.

**Builtins:** `len`, `str`, `repr`, `int`, `float`, `bool`, `abs`,
`min`, `max` (with `key=`, `default=`), `sum`, `round` (banker's
rounding like Python), `range`, `sorted` (`key=`, `reverse=`),
`reversed`, `enumerate`, `zip`, `list`, `tuple`, `dict`, `set`, `any`,
`all`, `chr`, `ord`, `isinstance` (with builtin type names), `print`
(to the browser console).

**`math`:** `import math` (or `from math import pi, sqrt`) at the top of the file works in
browser code: `pi`, `e`, `tau`, `inf`, `nan`, `sqrt`, `floor`, `ceil`,
`trunc`, `fabs`, `exp`, `log` (with a base), `log10`, `log2`, `log1p`,
`pow`, the trigonometric and hyperbolic functions, `atan2`, `hypot`,
`copysign`, `degrees`, `radians`, `isfinite`, `isnan`, `isinf`. They
become JavaScript's `Math` at compile time.

**Helpers from other files:** a plain function (or constant) imported
from another `.pyweb` file works in browser code like one defined in the
same file, along with the helpers and constants it uses.

**Python 3.15:** when the app runs on Python 3.15, browser code can also
unpack in comprehensions (`[*row for row in rows]`, `{**d for d in ds}`),
and `lazy import` is allowed in server code (it's a clear compile error
on older Pythons).

**Methods:**

- `str`: `upper lower strip lstrip rstrip split splitlines join replace
  startswith endswith find rfind index count title capitalize isdigit
  isnumeric isalpha isalnum isspace isupper islower zfill ljust rjust
  center format partition rpartition swapcase removeprefix removesuffix`
- `list`: `append extend insert pop remove index count clear sort
  reverse copy`
- `dict`: `get keys values items pop update setdefault copy clear`
- `set`: `add discard remove clear copy`

**Errors:** out-of-range indexes raise `IndexError`, missing keys
`KeyError`, bad conversions `ValueError`, mixing `str + int`
`TypeError`, division by zero `ZeroDivisionError`, so the same
`try/except` you would write in Python works.

## Not supported (compile errors)

Classes, `with`, `import` inside functions, generators (`yield`),
`global` state outside the page, the walrus operator, `*args`/`**kwargs`
parameters, slice assignment, `for`/`else` and `while`/`else`, keyword
arguments to arbitrary JavaScript functions, integers larger than
2**53 (written out, or as a power of two literals such as `2 ** 64`),
and any module-level name that only exists on the server
(imports, database handles, classes). For those, call an `@server`
function.

**Formatting the browser would print differently** is refused too, so
a page never shows something other than what Python would: the format
types `g`, `G`, `n` and `c`, `=` alignment, `_` as a thousands
separator, `,` together with zero padding, the `z` and space-sign options (in f-strings, `format()` and
`"...".format()` with the text written in the source), and in `%`
formatting `%g`, `%c`, `%(name)s` and `*` widths.

**Python methods with no browser version** are a compile error where
they are called on a value from your own code: `casefold`, `rsplit`,
`rindex`, `expandtabs`, `isdecimal`, `isidentifier`, `istitle`,
`isprintable`, `isascii`, `format_map`, `popitem`, `issubset`,
`issuperset`, `isdisjoint`, `symmetric_difference` and the set
`..._update` methods. Use the operator or a comprehension instead
(`a ^ b`, `all(x in b for x in a)`).

## Known differences

- JavaScript has one number type: `2.0` prints as `2` and `1/3` uses
  float arithmetic as in Python, but `int` and `float` are not
  distinguished when printing whole numbers.
- `dict` values in the browser are plain JSON objects, so keys are
  strings. Attribute access (`user.name`) and subscripting
  (`user["name"]`) both work on them.
- For the same reason a tuple is a list in the browser: `str((1, 2))`
  gives `[1, 2]`, and so does printing what `zip`, `enumerate`, `items`
  or `partition` return. Unpacking and indexing work as in Python.
- Whole numbers are exact up to 2**53. A larger literal is a compile
  error; a larger result computed while the page runs (`n ** 3` for a
  big `n`) loses its last digits.
- `True == 1` and `False == 0` hold when `True` or `False` is written in
  the comparison (`x == True`). Comparing two variables, one holding
  `True` and the other `1`, gives `False` in the browser.
- `round(x, n)` goes by the number itself, as Python does
  (`round(2.675, 2)` is `2.67`), except for an exact tie such as
  `round(0.125, 2)`, which rounds away from zero where Python rounds to
  the even digit. `round(x)` rounds ties to even as Python does.
- A format spec with a precision and no type on a number (`{x:.3}`)
  gives three decimals, where Python gives three significant digits.
  Write the type: `{x:.3f}`.
- `float("inf")` and `float("nan")` raise `ValueError`; use `math.inf`
  and `math.nan`.
- `print` writes to the browser console.
- Strings are UTF-16 in the browser: a character outside the Basic
  Multilingual Plane (most emoji) counts as two in `len()`, indexing
  and slicing, and strings compare by UTF-16 code units.

## Seeing the output

The compiled module for each page is readable JavaScript (minified only
by `pyweb build --production`). In `pyweb dev` open
`/static/<PageName>.js` to see exactly what runs in the browser.
