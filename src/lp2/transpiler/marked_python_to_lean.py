"""Translate Python written by `lean_to_py` back to Lean.

`lean_to_py` puts the Lean signature of each definition in a comment above it::

    # lean: def cnt (v : Int) (x0 : List Int) : Nat
    def cnt(v: int, x0: list[int]) -> int:

The signature supplies what Python cannot express: `Int` or `Nat`, type
parameters, and whether `and` joins propositions or Booleans. Everything else
comes from the Python code, so edits to it carry over. A theorem gets its
statement back with ``sorry`` for the proof, which Python does not hold.

A function without such a comment, or with other parameters than the comment
says, goes through the ordinary translator.
"""

import ast
import dataclasses
import io
import re
import tokenize

from lp2.ast.lean4_ast import *
from lp2.codegen.lean4_codegen import generate_lean
from lp2.codegen.lean_printer import print_def
from lp2.parser.lean_parser import LeanParser
from lp2.parser.python_parser import parse_python
from lp2.transpiler.lean4_to_python import (
    MARKER,
    _is_implicit_type,
    is_proposition,
    quantified_in,
)
from lp2.transpiler.lean_runtime import (
    ALIAS,
    DEFAULT,
    UNSUPPORTED,
    is_runtime_definition,
)
from lp2.transpiler.python_to_lean4 import py_to_lean

_MARK = f"# {MARKER} "
_RAW = "# lp2: untranslated Lean:"
_HELPER_MODULES = {"__future__", "typing", "dataclasses", "builtins", "functools"}

_PROP = LeanIdent("Prop")
_BOOL = LeanIdent("Bool")
_NAT = LeanIdent("Nat")

_ARITH = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.Div: "/",
    ast.FloorDiv: "/",
    ast.Mod: "%",
    ast.Pow: "^",
    ast.BitAnd: "&&&",
    ast.BitOr: "|||",
    ast.BitXor: "^^^",
    ast.LShift: "<<<",
    ast.RShift: ">>>",
}
# Python comparison -> operator between propositions, between Booleans
_COMPARE = {
    ast.Eq: ("=", "=="),
    ast.Is: ("=", "=="),
    ast.NotEq: ("≠", "!="),
    ast.IsNot: ("≠", "!="),
    ast.Lt: ("<", "<"),
    ast.LtE: ("≤", "≤"),
    ast.Gt: (">", ">"),
    ast.GtE: ("≥", "≥"),
    ast.In: ("∈", "∈"),
    ast.NotIn: ("∉", "∉"),
}
_BOOL_METHODS = {"isEmpty", "all", "any", "contains", "isSome", "isNone"}
_NAT_METHODS = {"length", "succ", "pred", "toNat", "natAbs"}
_SAME_LIST = {"append", "reverse", "filter", "take", "drop", "tail"}


def is_marked(source: str) -> bool:
    return re.search(rf"^\s*{re.escape(_MARK)}", source, re.M) is not None


class UntranslatableError(ValueError):
    def __init__(self, node: ast.AST, why: str = "") -> None:
        line = getattr(node, "lineno", "?")
        super().__init__(f"line {line}: cannot translate {why or type(node).__name__}")


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------


def _head(t: LeanExpr | None) -> tuple[str, list[LeanExpr]]:
    """The type constructor of *t* and its arguments."""
    args: list[LeanExpr] = []
    while isinstance(t, LeanApp):
        args.insert(0, t.arg)
        t = t.func
    if isinstance(t, LeanBinOp) and t.op == "×":
        return "Prod", [t.left, t.right]
    if isinstance(t, LeanTypeArrow):
        return "→", [t.from_type, t.to_type]
    return (t.name if isinstance(t, LeanIdent) else ""), args


def _arg(t: LeanExpr | None, constructor: str, index: int = 0) -> LeanExpr | None:
    name, args = _head(t)
    return args[index] if name == constructor and len(args) > index else None


def _list_of(t: LeanExpr | None) -> LeanExpr:
    return LeanApp(LeanIdent("List"), t or LeanHole())


def _option_of(t: LeanExpr | None) -> LeanExpr:
    return LeanApp(LeanIdent("Option"), t or LeanHole())


def _split_product(t: LeanExpr | None, count: int) -> list[LeanExpr | None]:
    """The component types of a tuple with *count* elements."""
    parts: list[LeanExpr | None] = []
    for _ in range(count - 1):
        parts.append(_arg(t, "Prod"))
        t = _arg(t, "Prod", 1)
    return [*parts, t]


def _unify(pattern: LeanExpr | None, t: LeanExpr | None, found: dict) -> None:
    """Fill in the type variables in *found* by matching *pattern* with *t*."""
    if isinstance(pattern, LeanIdent) and pattern.name in found:
        if t is not None and found[pattern.name] is None:
            found[pattern.name] = None if isinstance(t, LeanHole) else t
        return
    name, args = _head(pattern)
    other, values = _head(t)
    if name == other and len(args) == len(values):
        for a, v in zip(args, values, strict=True):
            _unify(a, v, found)


def _substitute(t: LeanExpr | None, found: dict) -> LeanExpr | None:
    """Replace type variables; None if nothing is known about the type."""
    if isinstance(t, LeanIdent) and t.name in found:
        return found[t.name]
    if isinstance(t, LeanApp):
        func = _substitute(t.func, found) or LeanHole()
        return LeanApp(func, _substitute(t.arg, found) or LeanHole())
    if isinstance(t, LeanBinOp):
        left = _substitute(t.left, found) or LeanHole()
        return LeanBinOp(left, t.op, _substitute(t.right, found) or LeanHole())
    if isinstance(t, LeanTypeArrow):
        source = _substitute(t.from_type, found) or LeanHole()
        return LeanTypeArrow(source, _substitute(t.to_type, found) or LeanHole())
    return t


# ---------------------------------------------------------------------------
# Reading the comments
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class _Mark:
    first: int  # line numbers in the Python source
    last: int
    lines: list[str]


def _read_comments(source: str) -> tuple[list[_Mark], list[_Mark]]:
    """The `# lean:` comments, and those with untranslated Lean."""
    marks: list[_Mark] = []
    raw: list[_Mark] = []
    in_raw = False
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type != tokenize.COMMENT:
            continue
        line = tok.start[0]
        if tok.string.startswith(_MARK):
            text = tok.string.removeprefix(_MARK)
            if text.startswith(" ") and marks and marks[-1].last == line - 1:
                marks[-1].lines.append(text)
                marks[-1].last = line
            else:
                marks.append(_Mark(line, line, [text]))
        elif tok.string == _RAW:
            raw.append(_Mark(line, line, []))
        elif in_raw and raw[-1].last == line - 1:
            raw[-1].lines.append(tok.string[4:])
            raw[-1].last = line
        in_raw = bool(raw) and raw[-1].last == line
    return marks, raw


def _parse_signature(text: str) -> LeanDef | None:
    parser = LeanParser(f"{text} := x\n")
    body = parser.parse_module().body
    if parser.skipped or len(body) != 1 or not isinstance(body[0], LeanDef):
        return None
    return body[0]


@dataclasses.dataclass
class _Function:
    """A definition's Lean signature, and its parameters as Python has them."""

    sig: LeanDef
    lifted: list[LeanParam]  # variables quantified in a theorem's statement
    params: list[LeanParam]  # the parameters Python has, in order

    @classmethod
    def of(cls, sig: LeanDef) -> "_Function":
        lifted = quantified_in(sig.return_type) if sig.is_theorem else []
        params = [
            p for p in sig.params + lifted if not (p.is_inst or _is_implicit_type(p))
        ]
        return cls(sig, lifted, params)

    def instantiate(
        self, args: list[LeanExpr | None]
    ) -> tuple[list[LeanExpr | None], LeanExpr | None]:
        """The parameter types and the result type for arguments of these types."""
        found: dict[str, LeanExpr | None] = {
            p.name: None for p in self.sig.params if _is_implicit_type(p)
        }
        for p, t in zip(self.params, args, strict=False):
            _unify(p.type, t, found)
        types = [_substitute(p.type, found) for p in self.params]
        return types, _substitute(self.sig.return_type, found)


# ---------------------------------------------------------------------------
# Expressions and statements
# ---------------------------------------------------------------------------


class _Scope:
    """Names visible at some point: Python name -> Lean name and type."""

    def __init__(self, module: "_Module", names: dict | None = None) -> None:
        self.module = module
        self.names: dict[str, tuple[str, LeanExpr | None]] = dict(names or {})
        self.functions: dict[str, _Function] = {}

    def bind(self, *names: tuple[str, str, LeanExpr | None]) -> "_Scope":
        inner = _Scope(self.module, self.names)
        inner.functions = dict(self.functions)
        for python, lean, typ in names:
            inner.names[python] = (lean, typ)
            inner.functions.pop(python, None)
        return inner

    def with_function(self, name: str, function: _Function) -> "_Scope":
        inner = self.bind((name, function.sig.name, None))
        inner.functions[name] = function
        return inner

    def function(self, name: str) -> _Function | None:
        if name in self.names:
            return self.functions.get(name)
        return self.module.functions.get(name)

    def is_library(self, name: str) -> bool:
        if name.startswith(ALIAS):
            return True
        return name not in self.names and name in self.module.library


def _lean_method(name: str) -> str:
    """Undo the renaming of `head?` and `get!`."""
    name = name.removeprefix(ALIAS)
    return re.sub("_bang$", "!", re.sub("_opt$", "?", name))


def _is_partial(e: ast.expr) -> bool:
    return isinstance(e, ast.Call) and ast.unparse(e.func) == "functools.partial"


class _Inverse:
    def __init__(self, scope: _Scope) -> None:
        self.scope = scope

    # ---- What type does an expression have? (None if unknown) ----

    def infer(self, e: ast.expr) -> LeanExpr | None:
        if isinstance(e, ast.Constant):
            return self._infer_constant(e)
        if isinstance(e, ast.Name):
            function = self.scope.function(e.id)
            if function is not None:
                return None if function.params else function.sig.return_type
            return self.scope.names.get(e.id, ("", None))[1]
        if isinstance(e, ast.Call):
            return self._infer_call(e)
        if isinstance(e, ast.List):
            return _list_of(self.infer(e.elts[0]) if e.elts else None)
        if isinstance(e, ast.Tuple):
            types = [self.infer(x) or LeanHole() for x in e.elts]
            result = types.pop()
            for t in reversed(types):
                result = LeanBinOp(t, "×", result)
            return result
        if isinstance(e, ast.Subscript):
            return self._infer_subscript(e)
        if isinstance(e, ast.IfExp):
            branches = [self.infer(e.body), self.infer(e.orelse)]
            options = [t for t in branches if _head(t)[0] == "Option"]
            return (options or [t for t in branches if t] or [None])[0]
        if isinstance(e, ast.BinOp):
            return self.infer(e.left) or self.infer(e.right)
        if isinstance(e, (ast.Compare, ast.BoolOp)):
            return _PROP if self.is_proposition(e) else _BOOL
        if isinstance(e, ast.UnaryOp):
            is_not = isinstance(e.op, ast.Not)
            return _BOOL if is_not else self.infer(e.operand)
        return None

    @staticmethod
    def _infer_constant(e: ast.Constant) -> LeanExpr | None:
        if e.value is None:
            return _option_of(None)
        names = {bool: "Bool", int: "Nat", float: "Float", str: "String"}
        name = names.get(type(e.value))
        return LeanIdent(name) if name else None

    def _infer_call(self, e: ast.Call) -> LeanExpr | None:
        if isinstance(e.func, ast.Attribute):
            return _list_of(_NAT) if ast.unparse(e.func).startswith("List.r") else None
        if not isinstance(e.func, ast.Name):
            return None
        function = self.scope.function(e.func.id)
        if function is not None:
            return function.instantiate([self.infer(a) for a in e.args])[1]
        if not self.scope.is_library(e.func.id) or not e.args:
            typ = self.scope.names.get(e.func.id, ("", None))[1]
            for _ in e.args:
                typ = _arg(typ, "→", 1)
            return typ
        return self._infer_method(_lean_method(e.func.id), e.args)

    def _infer_method(self, name: str, args: list[ast.expr]) -> LeanExpr | None:
        receiver = self.infer(args[0])
        if name in ("forall_", "exists_"):
            return _PROP
        if name in _BOOL_METHODS:
            return _BOOL
        if name in _NAT_METHODS:
            return _NAT
        if name in _SAME_LIST:
            return receiver
        if name in ("foldl", "foldr"):
            step = self.scope.function(args[1].id) if _is_name(args[1]) else None
            return step.sig.return_type if step else self.infer(args[2])
        if name in ("head?", "get?"):
            return _option_of(_arg(receiver, "List"))
        if name in ("headD", "get", "get!", "head!", "sum", "getD"):
            return _arg(receiver, "List") or _arg(receiver, "Option")
        if name in ("fst", "snd"):
            return _arg(receiver, "Prod", int(name == "snd"))
        return _list_of(None) if name in ("map", "zip") else None

    def _infer_subscript(self, e: ast.Subscript) -> LeanExpr | None:
        typ = self.infer(e.value)
        if isinstance(e.slice, ast.Slice):
            return typ
        if _head(typ)[0] == "Prod" and isinstance(e.slice, ast.Constant):
            return _arg(typ, "Prod", int(e.slice.value != 0))
        return _arg(typ, "List")

    def is_proposition(self, e: ast.expr) -> bool:
        """True if *e* was a `Prop` in Lean, judging by its form."""
        if isinstance(e, ast.Compare):
            return True
        if isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not):
            return self.is_proposition(e.operand)
        if isinstance(e, ast.BoolOp):
            return any(self.is_proposition(v) for v in e.values)
        return isinstance(e, ast.Call) and self._infer_call(e) == _PROP

    # ---- Expressions; `want` is the type the context expects, if known ----

    def expr(self, e: ast.expr, want: LeanExpr | None = None) -> LeanExpr:
        want = None if isinstance(want, LeanHole) else want
        element = _arg(want, "Option")
        if element is not None and self._needs_some(e):
            return LeanApp(LeanIdent("some"), self.expr(e, element))
        method = getattr(self, f"_expr_{type(e).__name__}", None)
        if method is None:
            raise UntranslatableError(e)
        return method(e, want)

    def _needs_some(self, e: ast.expr) -> bool:
        if isinstance(e, ast.IfExp) or self._is_let(e):
            return False  # decided in the branches and in the body
        typ = self.infer(e)
        return typ is not None and _head(typ)[0] != "Option"

    @staticmethod
    def _is_let(e: ast.expr) -> bool:
        return isinstance(e, ast.Call) and isinstance(e.func, ast.Lambda)

    def _expr_Constant(self, e: ast.Constant, want: LeanExpr | None) -> LeanExpr:
        if e.value is None:
            return LeanUnit() if _head(want)[0] == "Unit" else LeanIdent("none")
        if isinstance(e.value, bool):
            return LeanIdent(str(e.value)) if want == _PROP else LeanBool(e.value)
        if isinstance(e.value, int):
            return LeanNum(e.value)
        if isinstance(e.value, float):
            return LeanFloat(e.value)
        if isinstance(e.value, str):
            is_char = _head(want)[0] == "Char"
            return LeanChar(e.value) if is_char else LeanString(e.value)
        raise UntranslatableError(e)

    def _expr_Name(self, e: ast.Name, _want: LeanExpr | None) -> LeanExpr:
        if e.id in self.scope.names:
            return LeanIdent(self.scope.names[e.id][0])
        function = self.scope.function(e.id)
        return LeanIdent(function.sig.name if function else e.id)

    def _expr_List(self, e: ast.List, want: LeanExpr | None) -> LeanExpr:
        element = _arg(want, "List")
        return LeanListLit([self.expr(x, element) for x in e.elts])

    def _expr_Tuple(self, e: ast.Tuple, want: LeanExpr | None) -> LeanExpr:
        types = _split_product(want, len(e.elts))
        elts = [self.expr(x, t) for x, t in zip(e.elts, types, strict=True)]
        return LeanTupleLit(elts)

    def _expr_UnaryOp(self, e: ast.UnaryOp, want: LeanExpr | None) -> LeanExpr:
        if isinstance(e.op, ast.Not):
            typ = _PROP if want == _PROP else _BOOL
            op = "¬" if want == _PROP else "!"
            return LeanUnaryOp(op, self.expr(e.operand, typ))
        if isinstance(e.op, ast.USub):
            return LeanUnaryOp("-", self.expr(e.operand, want))
        raise UntranslatableError(e)

    def _expr_BoolOp(self, e: ast.BoolOp, want: LeanExpr | None) -> LeanExpr:
        typ = _PROP if want == _PROP else _BOOL
        first, *rest = e.values
        is_or = isinstance(e.op, ast.Or)
        if is_or and typ == _PROP and len(rest) == 1 and _is_not(first):
            hypothesis = self.expr(first.operand, _PROP)
            return LeanTypeArrow(hypothesis, self.expr(rest[0], _PROP))
        values = [self.expr(v, typ) for v in e.values]
        if typ == _BOOL:
            result = values[0]
            for v in values[1:]:
                result = LeanBinOp(result, "||" if is_or else "&&", v)
            return result
        result = values.pop()  # ∧ and ∨ associate to the right
        for v in reversed(values):
            result = LeanBinOp(v, "∨" if is_or else "∧", result)
        return result

    def _expr_BinOp(self, e: ast.BinOp, want: LeanExpr | None) -> LeanExpr:
        op = _ARITH.get(type(e.op))
        if op is None:
            raise UntranslatableError(e)
        typ = want if want is not None and _head(want)[0] else self.infer(e)
        if op == "+" and _head(typ)[0] in ("List", "String", "Array"):
            if isinstance(e.left, ast.List) and e.left.elts:
                result = self.expr(e.right, typ)
                for x in reversed(e.left.elts):
                    result = LeanBinOp(self.expr(x, _arg(typ, "List")), "::", result)
                return result
            op = "++"
        return LeanBinOp(self.expr(e.left, want), op, self.expr(e.right, want))

    def _expr_Compare(self, e: ast.Compare, want: LeanExpr | None) -> LeanExpr:
        operands = [e.left, *e.comparators]
        parts = [
            self._comparison(a, op, b, want)
            for a, op, b in zip(operands, e.ops, operands[1:], strict=False)
        ]
        result = parts.pop()
        for part in reversed(parts):
            result = LeanBinOp(part, "∧" if want == _PROP else "&&", result)
        return result

    def _comparison(
        self, left: ast.expr, op: ast.cmpop, right: ast.expr, want: LeanExpr | None
    ) -> LeanExpr:
        in_prop, in_bool = _COMPARE[type(op)]
        types = (self.infer(left), self.infer(right))
        if in_prop == "=" and want == _PROP and self._is_iff(left, right, types):
            return LeanBinOp(self.expr(left, _PROP), "↔", self.expr(right, _PROP))
        symbol = in_prop if want == _PROP else in_bool
        if want == _PROP and in_prop in ("=", "≠") and self._only_beq(types):
            symbol = in_bool
        if in_prop in ("∈", "∉"):
            return LeanBinOp(self.expr(left), symbol, self.expr(right))
        hints = [None if t == _PROP else t for t in types]
        option = next((t for t in hints if _head(t)[0] == "Option"), None)
        return LeanBinOp(
            self.expr(left, option or hints[1]),
            symbol,
            self.expr(right, option or hints[0]),
        )

    def _is_iff(self, left: ast.expr, right: ast.expr, types: tuple) -> bool:
        if any(isinstance(x, ast.Constant) for x in (left, right)) or _BOOL in types:
            return False
        return self.is_proposition(left) or self.is_proposition(right)

    def _only_beq(self, types: tuple) -> bool:
        """`=` cannot be decided on this type, but `==` can be."""
        return any(_head(t)[0] in self.scope.module.only_beq for t in types)

    def _expr_IfExp(self, e: ast.IfExp, want: LeanExpr | None) -> LeanExpr:
        want = want or self.infer(e)
        cond = self.expr(e.test, _PROP)
        return LeanIf(cond, self.expr(e.body, want), self.expr(e.orelse, want))

    def _expr_Lambda(self, e: ast.Lambda, want: LeanExpr | None) -> LeanExpr:
        names = [a.arg for a in e.args.args]
        inner = self.scope
        for name in names:
            inner = inner.bind((name, name, _arg(want, "→")))
            want = _arg(want, "→", 1)
        params = [LeanParam(n, None) for n in names]
        return LeanLambda(params, _Inverse(inner).expr(e.body, want))

    def _expr_Attribute(self, e: ast.Attribute, _want: LeanExpr | None) -> LeanExpr:
        if ast.unparse(e.value) == "List":
            return LeanIdent(f"List.{re.sub('_$', chr(39), e.attr)}")
        return LeanProj(self.expr(e.value), e.attr)

    def _expr_Subscript(self, e: ast.Subscript, _want: LeanExpr | None) -> LeanExpr:
        value = self.expr(e.value)
        if isinstance(e.slice, ast.Slice):
            return self._slice(e, value)
        is_component = isinstance(e.slice, ast.Constant)
        if is_component and _head(self.infer(e.value))[0] not in ("List", "Array"):
            return LeanProj(value, str(e.slice.value + 1))
        return LeanIndex(value, self.expr(e.slice, _NAT))

    def _slice(self, e: ast.Subscript, value: LeanExpr) -> LeanExpr:
        if e.slice.step is not None:
            raise UntranslatableError(e)
        if e.slice.upper is not None:
            value = LeanApp(LeanProj(value, "take"), self.expr(e.slice.upper, _NAT))
        if e.slice.lower is not None:
            value = LeanApp(LeanProj(value, "drop"), self.expr(e.slice.lower, _NAT))
        return value

    # ---- Calls ----

    def _expr_Call(self, e: ast.Call, want: LeanExpr | None) -> LeanExpr:
        if isinstance(e.func, ast.Lambda):
            return self._let(e, want)
        if e.keywords:
            return self._structure(e)
        if _is_partial(e):
            func, *args = e.args
            return self._apply(func, args)
        if isinstance(e.func, ast.Name) and self.scope.function(e.func.id) is None:
            name = e.func.id
            if name == DEFAULT:
                return LeanIdent("default")
            if name == UNSUPPORTED:
                raise UntranslatableError(
                    e, f"{ast.unparse(e.args[0])}, lost in Python"
                )
            if name in ("forall_", "exists_") and self.scope.is_library(name):
                return self._quantifier(e)
            if self.scope.is_library(name):
                return self._method(_lean_method(name), e.args)
            if name == "str" and name not in self.scope.names:
                return LeanApp(LeanIdent("toString"), self.expr(e.args[0]))
        return self._apply(e.func, e.args)

    def _apply(self, func: ast.expr, args: list[ast.expr]) -> LeanExpr:
        types: list[LeanExpr | None] = []
        if isinstance(func, ast.Name):
            function = self.scope.function(func.id)
            if function is not None:
                types = function.instantiate([self.infer(a) for a in args])[0]
            else:
                typ = self.scope.names.get(func.id, ("", None))[1]
                while _head(typ)[0] == "→":
                    types.append(_arg(typ, "→"))
                    typ = _arg(typ, "→", 1)
        types += [None] * (len(args) - len(types))
        result = self.expr(func)
        for a, t in zip(args, types, strict=False):
            result = LeanApp(result, self.expr(a, t))
        return result

    def _method(self, name: str, args: list[ast.expr]) -> LeanExpr:
        receiver, *rest = args
        typ = self.infer(receiver)
        element = _arg(typ, "List")
        wants: list[LeanExpr | None] = [None] * len(rest)
        if name in ("all", "any", "filter"):
            wants = [LeanTypeArrow(element or LeanHole(), _BOOL)]
        elif name in ("getD", "headD"):
            wants[-1] = element or _arg(typ, "Option")
        elif name == "append":
            wants = [typ]
        result: LeanExpr = LeanProj(self.expr(receiver), name)
        for a, t in zip(rest, wants, strict=True):
            result = LeanApp(result, self.expr(a, t))
        return result

    def _quantifier(self, e: ast.Call) -> LeanExpr:
        body = e.args[0]
        if not isinstance(body, ast.Lambda):
            raise UntranslatableError(e, "a quantifier over a named function")
        inner = self.scope
        for a in body.args.args:
            inner = inner.bind((a.arg, a.arg, self._bound_type(a.arg, body.body)))
        params = [LeanParam(a.arg, None) for a in body.args.args]
        kind = LeanForall if e.func.id == "forall_" else LeanExists
        return kind(params, _Inverse(inner).expr(body.body, _PROP))

    def _bound_type(self, name: str, body: ast.expr) -> LeanExpr | None:
        """The type of a bound variable, from `f(x)`, `x in xs` or `x < n`."""
        for node in ast.walk(body):
            if isinstance(node, ast.Call) and _is_name(node.func):
                function = self.scope.function(node.func.id)
                if function is None:
                    continue
                args = [None if _is_name(a, name) else self.infer(a) for a in node.args]
                types = function.instantiate(args)[0]
                for a, t in zip(node.args, types, strict=False):
                    if _is_name(a, name) and t is not None:
                        return t
            if not isinstance(node, ast.Compare) or not _is_name(node.left, name):
                continue
            typ = self.infer(node.comparators[0])
            if isinstance(node.ops[0], (ast.In, ast.NotIn)):
                typ = _arg(typ, "List")
            if typ is not None and not isinstance(node.comparators[0], ast.Constant):
                return typ
        return None

    def _let(self, e: ast.Call, want: LeanExpr | None) -> LeanExpr:
        """`(lambda x: body)(value)` is `let x := value; body`."""
        names = [a.arg for a in e.func.args.args]
        if len(e.args) == 1 and isinstance(e.args[0], ast.Starred):
            value = e.args[0].value
            types = _split_product(self.infer(value), len(names))
            pattern = LeanTupleLit([LeanIdent(n) for n in names])
            bound = [(n, n, t) for n, t in zip(names, types, strict=True)]
            body = _Inverse(self.scope.bind(*bound)).expr(e.func.body, want)
            return LeanLet("_", [], None, self.expr(value), body, pattern=pattern)
        if len(names) != len(e.args):
            raise UntranslatableError(e)
        bound = [(n, n, self.infer(a)) for n, a in zip(names, e.args, strict=True)]
        body = _Inverse(self.scope.bind(*bound)).expr(e.func.body, want)
        for name, value in reversed(list(zip(names, e.args, strict=True))):
            body = LeanLet(name, [], None, self.expr(value), body)
        return body

    def _structure(self, e: ast.Call) -> LeanExpr:
        fields = [(k.arg or "", self.expr(k.value)) for k in e.keywords]
        if ast.unparse(e.func) == "dataclasses.replace" and len(e.args) == 1:
            return LeanStructInst("", fields, source=self.expr(e.args[0]))
        if e.args or not isinstance(e.func, ast.Name):
            raise UntranslatableError(e)
        return LeanStructInst("" if e.func.id == "dict" else e.func.id, fields)

    # ---- Statements ----

    def block(self, stmts: list[ast.stmt], want: LeanExpr | None) -> LeanExpr:
        """The value of a function body; every path must end in a `return`."""
        if not stmts:
            raise ValueError("a function has a path without `return`")
        first, *rest = stmts
        if isinstance(first, ast.Return):
            value = first.value or ast.Constant(None)
            return self.expr(value, want)
        if isinstance(first, ast.If):
            cond = self.expr(first.test, _PROP)
            orelse = self.block(first.orelse or rest, want)
            return LeanIf(cond, self.block(first.body, want), orelse)
        if isinstance(first, ast.Match):
            return self._match(first, want)
        if isinstance(first, ast.FunctionDef):
            return self._local_function(first, rest, want)
        if isinstance(first, ast.Assign) and len(first.targets) == 1:
            return self._assignment(first, rest, want)
        raise UntranslatableError(first)

    def _assignment(
        self, stmt: ast.Assign, rest: list[ast.stmt], want: LeanExpr | None
    ) -> LeanExpr:
        target = stmt.targets[0]
        if isinstance(target, ast.Tuple):
            bound: list[tuple[str, str, LeanExpr | None]] = []
            pattern = self._target(target, self.infer(stmt.value), bound)
            body = _Inverse(self.scope.bind(*bound)).block(rest, want)
            return LeanLet("_", [], None, self.expr(stmt.value), body, pattern=pattern)
        if not isinstance(target, ast.Name):
            raise UntranslatableError(stmt)
        mark = self.scope.module.mark_above(stmt)
        sig = _parse_let(mark) if mark else None
        typ = sig.return_type if sig else None
        name = sig.name if sig else target.id
        inner = self.scope.bind((target.id, name, typ or self.infer(stmt.value)))
        body = _Inverse(inner).block(rest, want)
        return LeanLet(name, [], typ, self.expr(stmt.value, typ), body)

    def _target(self, e: ast.expr, typ: LeanExpr | None, bound: list) -> LeanExpr:
        if isinstance(e, ast.Tuple):
            types = _split_product(typ, len(e.elts))
            parts = zip(e.elts, types, strict=True)
            return LeanTupleLit([self._target(x, t, bound) for x, t in parts])
        if not isinstance(e, ast.Name):
            raise UntranslatableError(e)
        bound.append((e.id, e.id, typ))
        return LeanIdent(e.id)

    def _local_function(
        self, stmt: ast.FunctionDef, rest: list[ast.stmt], want: LeanExpr | None
    ) -> LeanExpr:
        names = [a.arg for a in stmt.args.args]
        mark = self.scope.module.mark_above(stmt)
        sig = _parse_let(mark) if mark else None
        if sig is None or len(_Function.of(sig).params) != len(names):
            params = [LeanParam(n, None) for n in names]
            sig = LeanDef(stmt.name, params, None, None)
        function = _Function.of(sig)
        inner = self.scope.with_function(stmt.name, function)
        value_scope = inner.bind(*_parameters(function, names))
        value = _Inverse(value_scope).block(stmt.body, sig.return_type)
        calls = {n.id for s in stmt.body for n in ast.walk(s) if _is_name(n)}
        return LeanLet(
            sig.name,
            sig.params,
            sig.return_type,
            value,
            _Inverse(inner).block(rest, want),
            is_rec=stmt.name in calls or bool(mark and "let rec " in mark[0]),
        )

    # ---- Pattern matching ----

    def _match(self, stmt: ast.Match, want: LeanExpr | None) -> LeanExpr:
        arms = []
        typ = self.infer(stmt.subject)
        for case in stmt.cases:
            reader = _PatternReader(self, case)
            pattern = reader.convert(case.pattern, typ)
            reader.check_guards()
            inner = _Inverse(self.scope.bind(*reader.bound))
            arms.append(LeanMatchArm(pattern, inner.block(reader.body, want)))
        return LeanMatch(self.expr(stmt.subject), arms)


class _PatternReader:
    """Reads one ``case``, undoing what `_CasePattern` does.

    ``case x if x is not None`` is ``some x``. ``case n if n >= 1`` followed by
    ``m = n - 1`` is ``m + 1``.
    """

    def __init__(self, inverse: _Inverse, case: ast.match_case) -> None:
        self.inverse = inverse
        self.body = list(case.body)
        self.bound: list[tuple[str, str, LeanExpr | None]] = []
        guard = case.guard
        is_and = isinstance(guard, ast.BoolOp) and isinstance(guard.op, ast.And)
        self.guards = list(guard.values) if is_and else [guard] if guard else []

    def check_guards(self) -> None:
        for g in self.guards:
            if isinstance(g, ast.Call) and ast.unparse(g.func) == UNSUPPORTED:
                raise UntranslatableError(
                    g, f"{ast.unparse(g.args[0])}, lost in Python"
                )
        if self.guards:
            raise UntranslatableError(self.guards[0], "a condition on a case")

    def _take_guard(self, name: str, op: type) -> ast.expr | None:
        for g in self.guards:
            if (
                isinstance(g, ast.Compare)
                and _is_name(g.left, name)
                and isinstance(g.ops[0], op)
                and len(g.ops) == 1
            ):
                self.guards.remove(g)
                return g.comparators[0]
        return None

    def _take_assignment(self, name: str, offset: int = 0) -> str | None:
        """Remove ``x = name - offset`` from the body and return ``x``."""
        value = f"{name} - {offset}" if offset else name
        for stmt in self.body:
            if not isinstance(stmt, ast.Assign) or not _is_name(stmt.targets[0]):
                return None
            if ast.unparse(stmt.value) == value:
                self.body.remove(stmt)
                return stmt.targets[0].id
        return None

    def convert(self, p: ast.pattern, typ: LeanExpr | None) -> LeanPattern:
        if isinstance(p, ast.MatchAs) and p.pattern is None:
            return self._capture(p.name, typ)
        if isinstance(p, ast.MatchOr):
            return LeanPatternOr([self.convert(q, typ) for q in p.patterns])
        if isinstance(p, ast.MatchSequence):
            return self._sequence(p, typ)
        if isinstance(p, ast.MatchSingleton) and p.value is None:
            return LeanPatternIdent("none")
        element = _arg(typ, "Option")
        if element is not None:
            return LeanPatternCtor("some", [self.convert(p, element)])
        if isinstance(p, ast.MatchSingleton):
            return LeanPatternIdent(str(p.value).lower())
        if isinstance(p, ast.MatchValue):
            value = ast.literal_eval(p.value)
            if isinstance(value, str):
                return LeanPatternLit(value)
            return LeanPatternNum(value)
        raise UntranslatableError(p)

    def _sequence(self, p: ast.MatchSequence, typ: LeanExpr | None) -> LeanPattern:
        element = _arg(typ, "Option")
        if element is not None:
            return LeanPatternCtor("some", [self._sequence(p, element)])
        if not self.inverse.scope.module.is_bracket(p):
            types = _split_product(typ, len(p.patterns))
            parts = zip(p.patterns, types, strict=True)
            return LeanPatternCtor("Prod.mk", [self.convert(q, t) for q, t in parts])
        patterns = list(p.patterns)
        result: LeanPattern = LeanPatternCtor("List.nil", [])
        if patterns and isinstance(patterns[-1], ast.MatchStar):
            name = patterns.pop().name
            result = self._variable(name, typ) if name else LeanPatternWild()
        heads = [self.convert(q, _arg(typ, "List")) for q in patterns]
        for head in reversed(heads):
            result = LeanPatternCtor("List.cons", [head, result])
        return result

    def _capture(self, name: str | None, typ: LeanExpr | None) -> LeanPattern:
        if name is None:
            return LeanPatternWild()
        constructor = self._take_guard(name, ast.Eq)
        if constructor is not None:
            if isinstance(constructor, ast.Call):
                raise UntranslatableError(constructor, ast.unparse(constructor))
            text = ast.unparse(constructor)
            return LeanPatternIdent(text)
        if self._take_guard(name, ast.IsNot) is not None:
            element = _arg(typ, "Option")
            return LeanPatternCtor("some", [self._capture(name, element)])
        offset = self._take_guard(name, ast.GtE)
        if offset is None:
            return self._variable(name, typ)
        count = ast.literal_eval(offset)
        renamed = self._take_assignment(name, count)
        result: LeanPattern = LeanPatternWild()
        if renamed is not None:
            self.bound.append((renamed, renamed, typ))
            result = LeanPatternIdent(renamed)
        for _ in range(count):
            result = LeanPatternCtor("Nat.succ", [result])
        return result

    def _variable(self, name: str, typ: LeanExpr | None) -> LeanPattern:
        if re.fullmatch(r"_[pv]\d+", name):
            # a name `lean_to_py` made up, for a variable or for `_`
            renamed = self._take_assignment(name)
            if renamed is None and not self._is_used(name):
                return LeanPatternWild()
            name = renamed or name
        self.bound.append((name, name, typ))
        return LeanPatternIdent(name)

    def _is_used(self, name: str) -> bool:
        nodes = [n for s in [*self.body, *self.guards] for n in ast.walk(s)]
        return any(_is_name(n, name) for n in nodes)


def _is_name(e: ast.AST, name: str | None = None) -> bool:
    return isinstance(e, ast.Name) and (name is None or e.id == name)


def _is_not(e: ast.expr) -> bool:
    return isinstance(e, ast.UnaryOp) and isinstance(e.op, ast.Not)


def _parse_let(mark: list[str]) -> LeanDef | None:
    match = re.match(r"let (rec )?(.*)", mark[0], re.S)
    return _parse_signature(f"def {match.group(2)}") if match else None


def _parameters(
    function: _Function, names: list[str]
) -> list[tuple[str, str, LeanExpr | None]]:
    """Bind the Python parameters *names* to those of the signature."""
    pairs = zip(names, function.params, strict=True)
    return [(name, p.name, p.type) for name, p in pairs]


# ---------------------------------------------------------------------------
# Modules
# ---------------------------------------------------------------------------


class _Module:
    def __init__(self, source: str) -> None:
        self.source = source
        self.lines = source.splitlines()
        self.tree = ast.parse(source)
        self.marks, self.raw = _read_comments(source)
        self.used: set[int] = set()
        self.functions: dict[str, _Function] = {}
        self.library = {"builtins"}
        self.only_beq: set[str] = {"Float"}
        for stmt in self.tree.body:
            if is_runtime_definition(stmt):
                self.library.add(stmt.name)
            elif isinstance(stmt, ast.FunctionDef):
                function = self._signature(stmt)
                if function is not None:
                    self.functions[stmt.name] = function
        self.predicates = {
            f.sig.name for f in self.functions.values() if f.sig.return_type == _PROP
        }

    def mark_above(self, stmt: ast.stmt) -> list[str] | None:
        decorators = getattr(stmt, "decorator_list", [])
        first = min([stmt.lineno, *(d.lineno for d in decorators)])
        for mark in self.marks:
            if mark.last == first - 1:
                self.used.add(mark.first)
                return mark.lines
        return None

    def is_bracket(self, p: ast.pattern) -> bool:
        """`[a, b]` and `(a, b)` are the same to Python's parser."""
        return ast.get_source_segment(self.source, p, padded=False)[0] == "["

    def _signature(self, stmt: ast.FunctionDef) -> _Function | None:
        mark = self.mark_above(stmt)
        sig = _parse_signature(mark[0]) if mark else None
        if sig is None:
            return None
        function = _Function.of(sig)
        names = [a.arg for a in stmt.args.args]
        return function if len(names) == len(function.params) else None

    def translate(self) -> str:
        """Every statement and every comment of its own, in source order."""
        items: list[tuple[int, str]] = []
        for stmt in self.tree.body:
            text = self._statement(stmt)
            if text:
                items.append((stmt.lineno, text))
        for mark in self.marks:
            if mark.first not in self.used:
                items.append((mark.first, "\n".join(mark.lines)))
        items += [(r.first, "\n".join(r.lines)) for r in self.raw]
        return "\n\n".join(text for _, text in sorted(items)) + "\n"

    def _statement(self, stmt: ast.stmt) -> str:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            return self._import(stmt)
        if is_runtime_definition(stmt):
            return ""
        if isinstance(stmt, ast.FunctionDef) and stmt.name in self.functions:
            return self._definition(stmt)
        mark = self.mark_above(stmt)
        if mark is None or isinstance(stmt, ast.FunctionDef):
            return self._ordinary(stmt)  # new, or its parameters were changed
        if mark == ["#eval"] and isinstance(stmt, ast.Expr):
            sig = LeanDef(
                "x", [], None, _Inverse(_Scope(self)).expr(stmt.value.args[0])
            )
            return "#eval" + print_def(sig).removeprefix("def x :=")
        if "instance" in mark[0]:
            return self._instance(stmt, mark[0])
        if isinstance(stmt, ast.ClassDef):
            self._check_fields(stmt, mark)
        return "\n".join(mark)

    @staticmethod
    def _import(stmt: ast.Import | ast.ImportFrom) -> str:
        if isinstance(stmt, ast.Import):
            names = [a.name for a in stmt.names]
        elif stmt.names[0].name == "*":
            return f"open {stmt.module}"
        else:
            names = [f"{stmt.module}.{a.name}" for a in stmt.names]
        kept = [n for n in names if n.split(".")[0] not in _HELPER_MODULES]
        return "\n".join(f"import {n}" for n in kept)

    @staticmethod
    def _check_fields(stmt: ast.ClassDef, mark: list[str]) -> None:
        """The comment describes the class, so it must not be out of date."""
        for s in stmt.body:
            target = s.target if isinstance(s, ast.AnnAssign) else None
            if isinstance(s, ast.Assign):
                target = s.targets[0]
            if _is_name(target) and not re.search(
                rf"^  {re.escape(target.id)}\b", "\n".join(mark), re.M
            ):
                raise UntranslatableError(
                    s, f"{target.id}: not in the `# lean:` comment"
                )

    def _ordinary(self, stmt: ast.stmt) -> str:
        first = min([stmt.lineno, *(d.lineno for d in _decorators(stmt))])
        source = "\n".join(self.lines[first - 1 : stmt.end_lineno])
        return generate_lean(py_to_lean(parse_python(source))).strip()

    def _definition(self, stmt: ast.FunctionDef) -> str:
        function = self.functions[stmt.name]
        sig = function.sig
        names = [a.arg for a in stmt.args.args]
        scope = _Scope(self).bind(*_parameters(function, names))
        outer = self.only_beq
        self.only_beq = outer | _beq_types(sig.params)
        try:
            inverse = _Inverse(scope)
            if sig.is_theorem:
                sig = self._statement_of(stmt, function, inverse)
            else:
                body = _without_docstring(stmt.body)
                value = inverse.block(body, sig.return_type)
                sig = dataclasses.replace(sig, value=value)
        finally:
            self.only_beq = outer
        return print_def(sig)

    def _statement_of(
        self, stmt: ast.FunctionDef, function: _Function, inverse: _Inverse
    ) -> LeanDef:
        """Rebuild a theorem's statement and its named hypotheses."""
        sig = function.sig
        body = _without_docstring(stmt.body)
        hypotheses: dict[int, LeanParam] = {}
        for p in function.params:
            if not is_proposition(p.type, self.predicates):
                continue
            # `lean_to_py` turned `(h : P) : Q` into `(not P) or Q`
            condition = _implication(body)
            if condition is None:
                raise UntranslatableError(
                    stmt, f"{stmt.name} without hypothesis {p.name}"
                )
            typ = inverse.expr(condition[0], _PROP)
            hypotheses[id(p)] = dataclasses.replace(p, type=typ)
            body = [ast.Return(condition[1])]
        statement = inverse.block(body, _PROP)

        def fill(outline: LeanExpr | None, statement: LeanExpr) -> LeanExpr:
            """Put the parts of *statement* where the outline has `_`."""
            if isinstance(outline, LeanForall):
                params = [hypotheses.get(id(p), p) for p in outline.params]
                return LeanForall(params, fill(outline.body, statement))
            if not isinstance(outline, LeanTypeArrow):
                return statement
            if isinstance(statement, LeanTypeArrow):
                rest = fill(outline.to_type, statement.to_type)
                return LeanTypeArrow(statement.from_type, rest)
            return fill(outline.to_type, statement)

        return dataclasses.replace(
            sig,
            params=[hypotheses.get(id(p), p) for p in sig.params],
            return_type=fill(sig.return_type, statement),
        )

    def _instance(self, stmt: ast.stmt, head: str) -> str:
        inverse = _Inverse(_Scope(self))
        if isinstance(stmt, ast.Assign):
            value = LeanDef("x", [], None, inverse.expr(stmt.value))
            return head + print_def(value).removeprefix("def x")
        lines = [f"{head} where"]
        for method in stmt.body:
            if not isinstance(method, ast.FunctionDef):
                continue
            names = [a.arg for a in method.args.args]
            inner = _Inverse(_Scope(self).bind(*((n, n, None) for n in names)))
            params = [LeanParam(n, None) for n in names]
            body = inner.block(method.body, None)
            text = print_def(LeanDef("x", [], None, LeanLambda(params, body)))
            if not params:
                text = print_def(LeanDef("x", [], None, body))
            value = text.removeprefix("def x :=\n").replace("\n", "\n  ")
            lines.append(f"  {method.name} :=\n  {value}")
        return "\n".join(lines)


def _decorators(stmt: ast.stmt) -> list[ast.expr]:
    return getattr(stmt, "decorator_list", [])


def _without_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    is_doc = isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
    return body[1:] if is_doc else body


def _implication(body: list[ast.stmt]) -> tuple[ast.expr, ast.expr] | None:
    value = body[0].value if isinstance(body[0], ast.Return) else None
    if (
        isinstance(value, ast.BoolOp)
        and isinstance(value.op, ast.Or)
        and len(value.values) == 2
        and _is_not(value.values[0])
    ):
        return value.values[0].operand, value.values[1]
    return None


def _beq_types(params: list[LeanParam]) -> set[str]:
    """Type parameters with `BEq` but without `DecidableEq`."""
    found: dict[str, set[str]] = {"BEq": set(), "DecidableEq": set()}
    for p in params:
        name, args = _head(p.type)
        if p.is_inst and name in found and args:
            found[name].add(_head(args[0])[0])
    return found["BEq"] - found["DecidableEq"]


def marked_python_to_lean(source: str) -> str:
    return _Module(source).translate()
