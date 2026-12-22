"""Print Lean AST with Lean's own precedences and layout.

Used for the signatures that Lean → Python records and for translating them
back, where the text has to mean exactly what the tree says.
"""

from collections.abc import Callable

from lp2.ast.lean4_ast import *

_APP = 1024
# operator -> (precedence, precedence of the left and of the right operand)
_INFIX: dict[str, tuple[int, int, int]] = {
    "↔": (20, 21, 21),
    "→": (25, 26, 25),
    "∨": (30, 31, 30),
    "||": (30, 30, 31),
    "∧": (35, 36, 35),
    "&&": (35, 35, 36),
    "×": (35, 36, 35),
    **dict.fromkeys(("=", "≠", "==", "!=", "<", ">", "≤", "≥"), (50, 51, 51)),
    "∈": (50, 51, 51),
    "∉": (50, 51, 51),
    "|||": (55, 55, 56),
    "^^^": (58, 58, 59),
    "&&&": (60, 60, 61),
    "+": (65, 65, 66),
    "-": (65, 65, 66),
    "++": (65, 65, 66),
    "::": (67, 68, 67),
    "*": (70, 70, 71),
    "/": (70, 70, 71),
    "%": (70, 70, 71),
    "<<<": (75, 75, 76),
    ">>>": (75, 75, 76),
    "^": (75, 76, 75),
}
_PREFIX = {"-": (75, 75), "¬": (40, 40), "!": (_APP, 40)}


def print_binder(p: LeanParam) -> str:
    typ = f" : {print_expr(p.type)}" if p.type else ""
    if p.is_inst:
        return f"[{print_expr(p.type)}]" if p.name == "_" else f"[{p.name}{typ}]"
    if not p.explicit:
        return f"{{{p.name}{typ}}}"
    default = f" := {print_expr(p.default)}" if p.default else ""
    return f"({p.name}{typ}{default})"


def _binders(params: list[LeanParam]) -> str:
    return "".join(f" {print_binder(p)}" for p in params)


def _quantified(params: list[LeanParam]) -> str:
    bare = [p.name if p.explicit and not p.type else print_binder(p) for p in params]
    return " ".join(bare)


def _string(text: str) -> str:
    escapes = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\t": "\\t", "\r": "\\r"}
    return "".join(escapes.get(c, c) for c in text)


def _let_head(e: LeanLet) -> str:
    name = print_expr(e.pattern) if e.pattern is not None else e.name
    typ = f" : {print_expr(e.type)}" if e.type else ""
    return f"let{' rec' if e.is_rec else ''} {name}{_binders(e.params)}{typ} :="


def _match_parts(e: LeanMatch) -> tuple[str, list[tuple[str, LeanExpr]]]:
    """The scrutinees, and each arm's patterns with its right-hand side."""
    split = isinstance(e.expr, LeanTupleLit) and all(
        isinstance(a.pattern, LeanPatternCtor)
        and a.pattern.name == "Prod.mk"
        and len(a.pattern.patterns) == len(e.expr.elts)
        for a in e.arms
    )
    if not split:
        return print_expr(e.expr), [(print_pattern(a.pattern), a.rhs) for a in e.arms]
    subject = ", ".join(print_expr(x) for x in e.expr.elts)
    return subject, [
        (", ".join(print_pattern(p) for p in a.pattern.patterns), a.rhs) for a in e.arms
    ]


def _inline_match(e: LeanMatch) -> str:
    subject, arms = _match_parts(e)
    body = " ".join(f"| {pat} => {_nested(rhs)}" for pat, rhs in arms)
    return f"match {subject} with {body}"


def _nested(e: LeanExpr) -> str:
    """An expression followed by more text that it must not swallow."""
    text = print_expr(e)
    return f"({text})" if ends_open(e) else text


def ends_open(e: LeanExpr) -> bool:
    if isinstance(e, LeanMatch):
        return True
    if isinstance(e, (LeanLet, LeanLambda)):
        return ends_open(e.body)
    return isinstance(e, LeanIf) and ends_open(e.else_expr)


def _projection(e: LeanProj) -> str:
    return f"{print_expr(e.expr, _APP + 1)}.{e.field}"


def _application(e: LeanApp) -> str:
    func = e.func
    if isinstance(func, LeanProj) and func.field in ("get?", "get!"):
        return f"{print_expr(func.expr, _APP + 1)}[{print_expr(e.arg)}]{func.field[-1]}"
    return f"{print_expr(func, _APP)} {print_expr(e.arg, _APP + 1)}"


def _struct_inst(e: LeanStructInst) -> str:
    fields = ", ".join(f"{n} := {print_expr(v)}" for n, v in e.fields)
    if e.source is not None:
        return f"{{ {print_expr(e.source)} with {fields} }}"
    return f"{{ {fields} : {e.struct_name} }}" if e.struct_name else f"{{ {fields} }}"


def _conditional(e: LeanIf) -> str:
    return (
        f"if {print_expr(e.cond)} then {_nested(e.then_expr)}"
        f" else {print_expr(e.else_expr)}"
    )


# node type -> (precedence of the result, text)
_PRINTERS: dict[type, tuple[int, Callable[..., str]]] = {
    LeanIdent: (_APP + 1, lambda e: e.name),
    LeanHole: (_APP + 1, lambda _: "_"),
    LeanUnit: (_APP + 1, lambda _: "()"),
    LeanSort: (_APP + 1, lambda e: "Type" if e.level is None else f"(Type {e.level})"),
    LeanFloat: (_APP + 1, lambda e: str(e.value)),
    LeanBool: (_APP + 1, lambda e: "true" if e.value else "false"),
    LeanString: (_APP + 1, lambda e: f'"{_string(e.value)}"'),
    LeanChar: (_APP + 1, lambda e: f"'{_string(e.value)}'"),
    LeanListLit: (
        _APP + 1,
        lambda e: f"[{', '.join(print_expr(x) for x in e.elts)}]",
    ),
    LeanTupleLit: (
        _APP + 1,
        lambda e: f"({', '.join(print_expr(x) for x in e.elts)})",
    ),
    LeanTypeSpec: (
        _APP + 1,
        lambda e: f"({print_expr(e.expr)} : {print_expr(e.type)})",
    ),
    LeanStructInst: (_APP + 1, _struct_inst),
    LeanSubtype: (
        _APP + 1,
        lambda e: (
            f"{{{e.var}{f' : {print_expr(e.type)}' if e.type else ''}"
            f" // {print_expr(e.pred)}}}"
        ),
    ),
    LeanProj: (_APP + 1, _projection),
    LeanIndex: (
        _APP + 1,
        lambda e: f"{print_expr(e.expr, _APP + 1)}[{print_expr(e.index)}]",
    ),
    LeanNamedArg: (_APP + 1, lambda e: f"({e.name} := {print_expr(e.value)})"),
    LeanApp: (_APP, _application),
    LeanTypeArrow: (
        25,
        lambda e: f"{print_expr(e.from_type, 26)} → {print_expr(e.to_type, 25)}",
    ),
    LeanLambda: (
        0,
        lambda e: f"fun {_quantified(e.params)} => {print_expr(e.body)}",
    ),
    LeanForall: (0, lambda e: f"∀ {_quantified(e.params)}, {print_expr(e.body)}"),
    LeanExists: (0, lambda e: f"∃ {_quantified(e.params)}, {print_expr(e.body)}"),
    LeanSigma: (
        0,
        lambda e: (
            f"{'Σ' + chr(39) if e.is_psigma else 'Σ'} {_quantified(e.params)},"
            f" {print_expr(e.body)}"
        ),
    ),
    LeanLet: (
        0,
        lambda e: f"{_let_head(e)} {_nested(e.value)}; {print_expr(e.body)}",
    ),
    LeanIf: (0, _conditional),
    LeanMatch: (0, _inline_match),
}


def print_expr(e: LeanExpr, prec: int = 0) -> str:
    """Print *e* on one line, in parentheses if it binds looser than *prec*."""
    if isinstance(e, LeanBinOp) and e.op in _INFIX:
        own, left, right = _INFIX[e.op]
        text = f"{print_expr(e.left, left)} {e.op} {print_expr(e.right, right)}"
    elif isinstance(e, LeanUnaryOp) and e.op in _PREFIX:
        own, inner = _PREFIX[e.op]
        text = f"{e.op}{print_expr(e.operand, inner)}"
    elif isinstance(e, LeanNum):
        own, text = (_APP + 1 if e.value >= 0 else 75), str(e.value)
    elif type(e) in _PRINTERS:
        own, printer = _PRINTERS[type(e)]
        text = printer(e)
    else:
        raise ValueError(f"Cannot print {type(e).__name__} {getattr(e, 'op', '')}")
    return f"({text})" if own < prec else text


def print_pattern(p: LeanPattern, nested: bool = False) -> str:
    if isinstance(p, LeanPatternWild):
        return "_"
    if isinstance(p, LeanPatternIdent):
        return p.name
    if isinstance(p, LeanPatternNum):
        return str(p.value)
    if isinstance(p, LeanPatternLit):
        return f'"{_string(p.value)}"'
    if isinstance(p, LeanPatternOr):
        return " | ".join(print_pattern(q) for q in p.patterns)
    if not isinstance(p, LeanPatternCtor):
        raise ValueError(f"Cannot print pattern {type(p).__name__}")
    if p.name == "List.nil":
        return "[]"
    if p.name == "Prod.mk":
        return f"({', '.join(print_pattern(q) for q in p.patterns)})"
    if p.name == "List.cons":
        head, tail = p.patterns
        text = f"{print_pattern(head, True)} :: {_print_tail(tail)}"
    elif p.name == "Nat.succ":
        offset, inner = 0, p
        while isinstance(inner, LeanPatternCtor) and inner.name == "Nat.succ":
            offset, inner = offset + 1, inner.patterns[0]
        text = f"{print_pattern(inner, True)} + {offset}"
    elif p.patterns:
        text = " ".join([p.name, *(print_pattern(q, True) for q in p.patterns)])
    else:
        return p.name
    return f"({text})" if nested else text


def _print_tail(p: LeanPattern) -> str:
    is_cons = isinstance(p, LeanPatternCtor) and p.name == "List.cons"
    return print_pattern(p, nested=not is_cons)


def print_body(e: LeanExpr, indent: int) -> str:
    """Print the value of a definition over several lines."""
    pad = "  " * indent
    if isinstance(e, LeanLet):
        if isinstance(e.value, (LeanMatch, LeanLet, LeanIf)):
            value = "\n" + print_body(e.value, indent + 1)
        else:
            value = f" {print_expr(e.value)}"
        return f"{pad}{_let_head(e)}{value}\n{print_body(e.body, indent)}"
    if isinstance(e, LeanIf):
        return (
            f"{pad}if {print_expr(e.cond)} then\n{print_body(e.then_expr, indent + 1)}\n"
            f"{pad}else\n{print_body(e.else_expr, indent + 1)}"
        )
    if isinstance(e, LeanMatch):
        subject, arms = _match_parts(e)
        lines = [f"{pad}match {subject} with"]
        for pat, rhs in arms:
            if isinstance(rhs, (LeanMatch, LeanLet, LeanIf)):
                lines.append(f"{pad}| {pat} =>\n{print_body(rhs, indent + 1)}")
            else:
                lines.append(f"{pad}| {pat} => {print_expr(rhs)}")
        return "\n".join(lines)
    return pad + print_expr(e)


def print_signature(d: LeanDef) -> str:
    keyword = "def"
    if d.is_theorem or d.is_lemma:
        keyword = "theorem"
    elif d.is_partial:
        keyword = "partial def"
    typ = f" : {print_expr(d.return_type)}" if d.return_type else ""
    if d.is_private:
        keyword = f"private {keyword}"
    return f"{keyword} {d.name}{_binders(d.params)}{typ}"


def print_def(d: LeanDef) -> str:
    if d.is_theorem or d.is_lemma:
        return f"{print_signature(d)} := by\n  sorry"
    if d.value is None:
        raise ValueError(f"{d.name} has no value")
    return f"{print_signature(d)} :=\n{print_body(d.value, 1)}"


def _field(p: LeanParam) -> str:
    typ = f" : {print_expr(p.type)}" if p.type else ""
    return f"  {p.name}{typ}{f' := {print_expr(p.default)}' if p.default else ''}"


def print_structure(s: LeanStructure | LeanClass) -> list[str]:
    keyword = "class" if isinstance(s, LeanClass) else "structure"
    extends = ", ".join(print_expr(e) for e in s.extends)
    head = f"{keyword} {s.name}{_binders(s.params)}"
    lines = [f"{head}{f' extends {extends}' if extends else ''} where"]
    lines += [_field(f) for f in s.fields]
    return lines + _deriving(s.deriving)


def print_inductive(d: LeanInductive) -> list[str]:
    typ = "" if isinstance(d.type, LeanSort) else f" : {print_expr(d.type)}"
    lines = [f"inductive {d.name}{_binders(d.params)}{typ} where"]
    for c in d.constructors:
        result = f" : {print_expr(c.type)}" if c.type else ""
        lines.append(f"  | {c.name}{_binders(c.fields)}{result}")
    return lines + _deriving(d.deriving)


def _deriving(names: list[str]) -> list[str]:
    return [f"  deriving {', '.join(names)}"] if names else []


def print_instance_head(i: LeanInstance) -> str:
    name = f" {i.name}" if i.name and i.name != "_" else ""
    local = "local " if i.is_local else ""
    return f"{local}instance{name}{_binders(i.params)} : {print_expr(i.type)}"
