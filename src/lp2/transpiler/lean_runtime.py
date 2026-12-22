"""Python definitions of the Lean library functions that translated code uses.

The transpiler writes ``xs.foldl f a`` as ``foldl(xs, f, a)`` and
``List.range n`` as ``List.range(n)``. Neither name exists in Python, so the
definitions a module needs are put at its top, which keeps the output
self-contained. Names the module defines itself are left alone.

``Option`` values are ``None`` or the bare value.
"""

import ast
from collections.abc import Iterator

from lp2.ast.python_ast import *

UNSUPPORTED = "lp2_unsupported"

# Lean's `default` depends on the type, which Python does not know. It mostly
# stands for an index out of range, so evaluating it is that error.
DEFAULT = "lp2_default"

# `value.method args`, as a function whose first argument is the value.
# Builtins are qualified because a module may define `len`, `map`, `max`...
_METHODS = {
    # List
    "length": ("xs", "builtins.len(xs)"),
    "isEmpty": ("xs", "builtins.len(xs) == 0"),
    "append": ("xs, ys", "xs + ys"),
    "reverse": ("xs", "xs[::-1]"),
    "map": ("xs, f", "[f(x) for x in xs]"),
    "filter": ("xs, p", "[x for x in xs if p(x)]"),
    "all": ("xs, p", "builtins.all(p(x) for x in xs)"),
    "any": ("xs, p", "builtins.any(p(x) for x in xs)"),
    "foldl": ("xs, f, init", "functools.reduce(f, xs, init)"),
    "foldr": (
        "xs, f, init",
        "functools.reduce(lambda acc, x: f(x, acc), xs[::-1], init)",
    ),
    "sum": ("xs", "builtins.sum(xs)"),
    "zip": ("xs, ys", "builtins.list(builtins.zip(xs, ys))"),
    "take": ("xs, n", "xs[:n]"),
    "drop": ("xs, n", "xs[n:]"),
    "tail": ("xs", "xs[1:]"),
    "contains": ("xs, x", "x in xs"),
    "head_opt": ("xs", "xs[0] if xs else None"),
    "head_bang": ("xs", "xs[0]"),
    "headD": ("xs, d", "xs[0] if xs else d"),
    "get": ("xs, i", "xs[i]"),
    "get_bang": ("xs, i", "xs[i]"),
    "get_opt": ("xs, i", "xs[i] if i < builtins.len(xs) else None"),
    # Option
    "isSome": ("x", "x is not None"),
    "isNone": ("x", "x is None"),
    # Prod
    "fst": ("p", "p[0]"),
    "snd": ("p", "p[1]"),
    # Numbers
    "succ": ("n", "n + 1"),
    "pred": ("n", "builtins.max(n - 1, 0)"),
    "toNat": ("n", "builtins.max(n, 0)"),
    "natAbs": ("n", "builtins.abs(n)"),
    "toFloat": ("n", "builtins.float(n)"),
}

_GET_D = """def getD(xs, *args):
    # `xs.getD i d` on a list, `x.getD d` on an option
    if builtins.len(args) == 1:
        return args[0] if xs is None else xs
    i, d = args
    return xs[i] if i < builtins.len(xs) else d"""

# Only a quantifier over a finite domain can be decided
_QUANTIFIERS = {"forall_": ("∀", "all"), "exists_": ("∃", "any")}

# Put before a name of `_METHODS` that the module uses for something else
ALIAS = "lp2_"

# `Namespace.function`, with the arguments in Lean's order
_NAMESPACES = {
    "List": {
        "nil": "[]",
        "cons": "lambda x, xs: [x] + xs",
        "length": "lambda xs: builtins.len(xs)",
        "range": "lambda n: builtins.list(builtins.range(n))",
        "range_": "lambda s, n: builtins.list(builtins.range(s, s + n))",
        "replicate": "lambda n, x: [x] * n",
        "append": "lambda xs, ys: xs + ys",
        "reverse": "lambda xs: xs[::-1]",
        "map": "lambda f, xs: [f(x) for x in xs]",
        "filter": "lambda p, xs: [x for x in xs if p(x)]",
        "foldl": "lambda f, init, xs: functools.reduce(f, xs, init)",
        "foldr": "lambda f, init, xs: "
        "functools.reduce(lambda acc, x: f(x, acc), xs[::-1], init)",
        "all": "lambda xs, p: builtins.all(p(x) for x in xs)",
        "any": "lambda xs, p: builtins.any(p(x) for x in xs)",
        "sum": "lambda xs: builtins.sum(xs)",
        "zipWith": "lambda f, xs, ys: [f(x, y) for x, y in builtins.zip(xs, ys)]",
        "zip": "lambda xs, ys: builtins.list(builtins.zip(xs, ys))",
        "take": "lambda n, xs: xs[:n]",
        "drop": "lambda n, xs: xs[n:]",
    },
    "Nat": {
        "zero": "0",
        "succ": "lambda n: n + 1",
        "pred": "lambda n: builtins.max(n - 1, 0)",
        "sub": "lambda a, b: builtins.max(a - b, 0)",
        "max": "lambda a, b: builtins.max(a, b)",
        "min": "lambda a, b: builtins.min(a, b)",
    },
    "Int": {
        "toNat": "lambda n: builtins.max(n, 0)",
        "natAbs": "lambda n: builtins.abs(n)",
        "ofNat": "lambda n: n",
    },
    "Prod": {
        "mk": "lambda a, b: (a, b)",
        "fst": "lambda p: p[0]",
        "snd": "lambda p: p[1]",
    },
}


def _nodes(node: object) -> Iterator[PyNode]:
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _nodes(item)
    elif isinstance(node, PyNode):
        yield node
        for value in vars(node).values():
            yield from _nodes(value)


def is_library_method(name: str) -> bool:
    return name in _METHODS or name == "getD"


def _function(name: str) -> str | None:
    base = name.removeprefix(ALIAS)
    if base != name and is_library_method(base):
        source = _function(base)
        return source and source.replace(f"def {base}(", f"def {name}(", 1)
    if name in _METHODS:
        args, result = _METHODS[name]
        return f"def {name}({args}):\n    return {result}"
    if name == "getD":
        return _GET_D
    if name in _QUANTIFIERS:
        symbol, decide = _QUANTIFIERS[name]
        message = f"{symbol} over an unbounded domain cannot be decided"
        return (
            f"def {name}(p, domain=None):\n"
            f"    if domain is None:\n"
            f"        raise NotImplementedError({message!r})\n"
            f"    return builtins.{decide}(p(x) for x in domain)"
        )
    if name == DEFAULT:
        message = "no value here; Lean uses the default of the type"
        return f"def {name}():\n    raise IndexError({message!r})"
    if name == UNSUPPORTED:
        return f"def {name}(what):\n    raise NotImplementedError(what)"
    return None


def _namespace(name: str, members: list[str]) -> str:
    lines = [f"class {name}:"]
    for member in members:
        value = _NAMESPACES[name][member]
        if value.startswith("lambda"):
            value = f"staticmethod({value})"
        lines.append(f"    {member} = {value}")
    return "\n".join(lines)


def is_runtime_definition(node: ast.stmt) -> bool:
    """True for a definition that `runtime_prelude` wrote and nobody changed."""
    if isinstance(node, ast.FunctionDef):
        source = _function(node.name)
    elif isinstance(node, ast.ClassDef) and node.name in _NAMESPACES:
        names = [t.id for s in node.body for t in _targets(s)]
        if any(n not in _NAMESPACES[node.name] for n in names):
            return False
        source = _namespace(node.name, names)
    else:
        return False
    return source is not None and ast.unparse(ast.parse(source)) == ast.unparse(node)


def _targets(node: ast.stmt) -> list[ast.Name]:
    targets = node.targets if isinstance(node, ast.Assign) else []
    return [t for t in targets if isinstance(t, ast.Name)]


def runtime_prelude(body: list[PyStmt]) -> list[PyStmt]:
    """Definitions and imports that *body* needs, except names it defines."""
    defined = {n.name for n in body if isinstance(n, (PyFunctionDef, PyClassDef))}
    names: set[str] = set()
    members: dict[str, set[str]] = {}
    for node in _nodes(body):
        if isinstance(node, PyName):
            names.add(node.id)
        elif isinstance(node, PyAttribute) and isinstance(node.value, PyName):
            members.setdefault(node.value.id, set()).add(node.attr)

    sources = [
        source
        for name in sorted(names - defined)
        if (source := _function(name)) is not None
    ]
    for name in sorted(set(members) & set(_NAMESPACES) - defined):
        known = sorted(members[name] & set(_NAMESPACES[name]))
        if known:
            sources.append(_namespace(name, known))

    text = "\n".join(sources)
    imports: list[PyStmt] = [
        PyImport(names=[module])
        for module in ("builtins", "dataclasses", "functools")
        if module in members or f"{module}." in text
    ]
    return imports + [PyRaw(text=source) for source in sources]
