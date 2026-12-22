import dataclasses
import keyword
from collections.abc import Callable
from typing import Any

from lp2.ast.lean4_ast import *
from lp2.ast.python_ast import *
from lp2.transpiler.lean_division import resolve_division


class _Ctx:
    """Module-wide facts used to choose how projections are rendered."""

    def __init__(self) -> None:
        self.defs: set[str] = set()  # dotted def names defined in the module
        self.explicit: dict[str, list[str]] = {}  # def name -> explicit params
        self.structs: dict[str, set[str]] = {}  # structure name -> field names
        self.locals: set[str] = set()  # names bound in the current def
        self.local_types: dict[str, str] = {}  # param name -> head type name


_CTX = _Ctx()


def _sanitize_identifier(name: str) -> str:
    result = "".join(
        c if c.isascii() and (c.isalnum() or c == "_") else "_" for c in name
    )
    if (
        not result
        or not result.isidentifier()
        or result[0].isdigit()
        or keyword.iskeyword(result)
    ):
        result = "_" + result
    return result


def _dedup_names(names: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    result: list[str] = []
    for n in names:
        clean = _sanitize_identifier(n)
        if clean in seen:
            seen[clean] += 1
            clean = f"{clean}_{seen[clean]}"
        else:
            seen[clean] = 0
        result.append(clean)
    return result


_LEAN_TYPE_TO_PY = {
    "Int": PyName("int"),
    "Nat": PyName("int"),
    "ℕ": PyName("int"),
    "ℤ": PyName("int"),
    "ℚ": PyName("float"),
    "ℝ": PyName("float"),
    "ℂ": PyName("complex"),
    "Float": PyName("float"),
    "Rat": PyName("float"),
    "Real": PyName("float"),
    "Bool": PyName("bool"),
    "String": PyName("str"),
    "Char": PyName("str"),
    "Unit": PyName("None"),
    "List": PyName("list"),
    "Option": PyName("Optional"),
    "Prod": PyName("tuple"),
    "HashMap": PyName("dict"),
    "Set": PyName("set"),
}


def _cmd_to_stmts(node: LeanCommand) -> list[PyStmt]:
    """Convert a command to zero or more Python statements.

    Handles sections and namespaces by inlining their children
    (directory structure replaces the namespace wrapping).
    """
    if isinstance(node, (LeanSection, LeanNamespace)):
        result: list[PyStmt] = []
        for c in node.commands:
            result.extend(_cmd_to_stmts(c))
        return result
    stmt = _cmd_to_stmt(node)
    return [stmt] if stmt is not None else []


def _collect_module_names(cmds: list[LeanCommand]) -> None:
    for c in cmds:
        if isinstance(c, (LeanSection, LeanNamespace)):
            _collect_module_names(c.commands)
        elif isinstance(c, LeanDef):
            _CTX.defs.add(c.name)
            _CTX.explicit[c.name] = [p.name for p in c.params if p.explicit]
        elif isinstance(c, (LeanStructure, LeanClass)):
            _CTX.structs[c.name] = {f.name for f in c.fields}


def _has_structure(cmds: list[LeanCommand]) -> bool:
    for c in cmds:
        if isinstance(c, (LeanSection, LeanNamespace)) and _has_structure(c.commands):
            return True
        if isinstance(c, (LeanStructure, LeanClass)):
            return True
    return False


def lean_to_py(node: LeanNode) -> PyNode:
    if isinstance(node, LeanModule):
        global _CTX
        _CTX = _Ctx()
        resolve_division(node)
        _collect_module_names(node.body)
        body: list[PyStmt] = []
        for imp in node.imports:
            body.append(PyImport(names=[imp]))
        for cmd in node.body:
            body.extend(_cmd_to_stmts(cmd))
        # Prepend typing imports for Any/Optional fallback type annotations
        # Lazy annotations: Lean types such as `Fin n` refer to parameters
        header: list[PyStmt] = [
            PyImport(names=["__future__.annotations"]),
            PyImport(names=["typing.Any", "typing.Optional"]),
        ]
        if _has_structure(node.body):
            header.append(PyImport(names=["dataclasses.dataclass"]))
        return PyModule(body=header + body)
    raise ValueError(f"Unknown node: {type(node).__name__}")


# ---------------------------------------------------------------------------
# _cmd_to_stmt  dispatch
# ---------------------------------------------------------------------------


def _cmd_to_stmt_ns(n: LeanNamespace) -> PyStmt | None:
    stmts = []
    for c in n.commands:
        stmts.extend(_cmd_to_stmts(c))
    return PyClassDef(name=_sanitize_identifier(n.name), bases=[], body=stmts)


_CMD_TO_STMT = {
    LeanDef: lambda n: _def_to_func(n),
    LeanStructure: lambda n: _structure_to_class(n),
    LeanClass: lambda n: _structure_to_class(n),
    LeanInductive: lambda n: _inductive_to_class(n),
    LeanAxiom: lambda _: PyPass(),
    LeanExample: lambda n: (
        PyExprStmt(
            expr=PyCall(
                func=PyName("print"),
                args=[_expr_to_py(n.expr)],
            )
        )
        if n.expr
        else None
    ),
    LeanOpen: lambda n: PyImport(names=[f"{name}.*" for name in n.names]),
    LeanInstance: lambda n: _instance_to_stmt(n),
    LeanRaw: lambda n: PySkipTranspile(
        source_lines=n.text.splitlines(), reason="lp2: untranslated Lean"
    ),
    LeanVariable: lambda _: None,
    LeanNamespace: _cmd_to_stmt_ns,
}


def _cmd_to_stmt(node: LeanCommand) -> PyStmt | None:
    handler = _CMD_TO_STMT.get(type(node))
    if handler:
        return handler(node)
    return None


def _binder_names(node: object, out: set[str]) -> None:
    """Collect every name bound anywhere inside ``node``."""
    if isinstance(node, LeanParam):
        out.add(node.name)
    elif isinstance(node, LeanLet):
        out.add(node.name)
    elif isinstance(node, (LeanPatternIdent,)):
        out.add(node.name)
    elif isinstance(node, LeanSubtype):
        out.add(node.var)
    if isinstance(node, LeanLet) and node.pattern is not None:
        for ident in _pattern_idents(node.pattern):
            out.add(ident)
    if dataclasses.is_dataclass(node):
        for f in dataclasses.fields(node):
            v = getattr(node, f.name)
            if isinstance(v, list):
                for item in v:
                    _binder_names(item, out)
            elif isinstance(v, tuple):
                for item in v:
                    _binder_names(item, out)
            elif dataclasses.is_dataclass(v):
                _binder_names(v, out)


def _pattern_idents(node: LeanExpr) -> list[str]:
    if isinstance(node, LeanIdent):
        return [node.name]
    if isinstance(node, LeanTupleLit):
        return [n for e in node.elts for n in _pattern_idents(e)]
    if isinstance(node, LeanTypeSpec):
        return _pattern_idents(node.expr)
    return []


def _head_name(t: LeanExpr | None) -> str | None:
    while isinstance(t, LeanApp):
        t = t.func
    return t.name if isinstance(t, LeanIdent) else None


def _lift_foralls(
    expr: LeanExpr | None, add_param: Callable[[LeanParam], None]
) -> LeanExpr | None:
    """Strip leading ∀ binders (also under `let`s), passing each to add_param."""
    if isinstance(expr, LeanForall):
        for fp in expr.params:
            add_param(fp)
        return _lift_foralls(expr.body, add_param)
    if isinstance(expr, LeanLet) and not expr.is_rec:
        body = _lift_foralls(expr.body, add_param)
        return dataclasses.replace(expr, body=body)
    return expr


def _fill_struct_name(value: LeanExpr | None, struct_name: str | None) -> None:
    while isinstance(value, (LeanLet, LeanHave)):
        value = value.body
    if (
        isinstance(value, LeanStructInst)
        and not value.struct_name
        and struct_name in _CTX.structs
    ):
        value.struct_name = struct_name


def _is_implicit_type(p: LeanParam) -> bool:
    """True for ``{α : Type}``, but not for an implicit value like ``{n : Nat}``."""
    typ = p.type
    while isinstance(typ, LeanApp):
        typ = typ.func
    return not p.explicit and (
        isinstance(typ, LeanSort)
        or (isinstance(typ, LeanIdent) and typ.name in ("Type", "Sort"))
    )


_type_vars: set[str] = set()  # type parameters of the definition being translated


def _def_to_func(node: LeanDef, in_class: bool = False) -> PyFunctionDef:
    global _type_vars
    outer_type_vars = _type_vars
    _type_vars = {p.name for p in node.params if _is_implicit_type(p)}
    try:
        return _translate_def(node, in_class)
    finally:
        _type_vars = outer_type_vars


def _translate_def(node: LeanDef, in_class: bool = False) -> PyFunctionDef:
    _CTX.locals = set()
    _binder_names(node, _CTX.locals)
    _CTX.local_types = {
        p.name: h for p in node.params if (h := _head_name(p.type)) is not None
    }
    _fill_struct_name(node.value, _head_name(node.return_type))
    if isinstance(node.return_type, LeanSubtype):
        node = dataclasses.replace(node, value=_erase_subtype_proof(node.value))
    name = _sanitize_identifier(node.name)
    py_args_raw = []
    # Type arguments and instances are never passed at a call site
    params = [p for p in node.params if not (p.is_inst or _is_implicit_type(p))]

    for p in params:
        py_ann = _lean_type_to_py(p.type) if p.type else None
        py_default = _expr_to_py(p.default) if p.default else None
        py_args_raw.append((p.name, py_ann, py_default))

    existing_names = {p.name for p in node.params}

    def add_param(fp: LeanParam) -> None:
        if fp.name not in existing_names:
            py_ann = _lean_type_to_py(fp.type) if fp.type else None
            py_args_raw.append((fp.name, py_ann, None))
            existing_names.add(fp.name)

    if node.is_theorem or node.is_lemma or isinstance(node.value, LeanBy):
        return_type_expr = _lift_foralls(node.return_type, add_param)
    else:
        return_type_expr = node.return_type
        while isinstance(return_type_expr, LeanForall):
            for fp in return_type_expr.params:
                add_param(fp)
            return_type_expr = return_type_expr.body

    deduped = _dedup_names([r[0] for r in py_args_raw])
    py_args = [(deduped[i], r[1], r[2]) for i, r in enumerate(py_args_raw)]

    # For theorems/lemmas, use the statement (return type) as the body.
    # Regular defs use the value expression as body.
    if node.is_theorem or node.is_lemma:
        if return_type_expr:
            body = _expr_to_stmts(return_type_expr)
        else:
            body = [PyPass()]
        py_return = PyName("bool") if return_type_expr else None
    elif node.value and isinstance(node.value, LeanBy) and return_type_expr:
        body = _expr_to_stmts(return_type_expr)
        py_return = PyName("bool")
    else:
        py_return = _lean_type_to_py(return_type_expr) if return_type_expr else None
        body = _expr_to_stmts(node.value) if node.value else [PyPass()]

    if (
        py_return == PyName("None")
        or isinstance(py_return, PyName)
        and py_return.id == "None"
    ):
        body = _ensure_return(body)

    return PyFunctionDef(
        name=name,
        args=py_args,
        return_type=py_return,
        body=body,
        decorators=[PyName("staticmethod")] if in_class else [],
    )


def _instance_class_name(node: LeanInstance) -> str:
    if node.name and node.name != "_":
        return _sanitize_identifier(node.name)
    parts = ["inst"]
    t = node.type
    heads: list[str] = []
    while isinstance(t, LeanApp):
        heads.insert(0, _head_name(t.arg) or "")
        t = t.func
    if isinstance(t, LeanIdent):
        heads.insert(0, t.name)
    parts.extend(h for h in heads[:2] if h)
    return _sanitize_identifier("".join(p.replace(".", "") for p in parts))


def _instance_to_stmt(node: LeanInstance) -> PyStmt:
    name = _instance_class_name(node)
    if node.value is not None and not node.methods:
        return PyAssign(target=PyName(name), value=_expr_to_py(node.value))
    methods: list[PyStmt] = [_def_to_func(m, in_class=True) for m in node.methods]
    return PyClassDef(name=name, bases=[], body=methods or [PyPass()])


def _structure_to_class(node: LeanStructure) -> PyClassDef:
    global _type_vars
    outer_type_vars = _type_vars
    _type_vars = {
        p.name
        for p in node.params
        if isinstance(p.type, LeanSort)
        or (isinstance(p.type, LeanIdent) and p.type.name in ("Type", "Sort"))
    }
    try:
        return _translate_structure(node)
    finally:
        _type_vars = outer_type_vars


def _translate_structure(node: LeanStructure) -> PyClassDef:
    body = []
    for field in node.fields:
        py_ann = _lean_type_to_py(field.type) if field.type else None
        field_name = _sanitize_identifier(field.name)
        if py_ann:
            body.append(
                PyAnnAssign(
                    target=PyName(field_name),
                    annotation=py_ann,
                    value=_expr_to_py(field.default) if field.default else None,
                )
            )
        else:
            body.append(
                PyAssign(
                    target=PyName(field_name),
                    value=PyConstant(None),
                )
            )
    return PyClassDef(
        name=_sanitize_identifier(node.name),
        bases=[],
        body=body or [PyPass()],
        decorators=[PyName("dataclass")],
    )


def _inductive_to_class(node: LeanInductive) -> PyClassDef:
    ctors = []
    for ctor in node.constructors:
        field_types = []
        for f in ctor.fields:
            field_types.append(_lean_type_to_py(f.type) if f.type else PyName("Any"))
        ctors.append((ctor.name, field_types))
    body = [PyPass()]
    return PyClassDef(name=_sanitize_identifier(node.name), bases=[], body=body)


def _ensure_return(stmts: list[PyStmt]) -> list[PyStmt]:
    if not stmts:
        return [PyReturn(value=None)]
    if isinstance(stmts[-1], PyReturn):
        return stmts
    if isinstance(stmts[-1], PyExprStmt):
        stmts = stmts[:-1] + [PyReturn(value=stmts[-1].expr)]
        return stmts
    return stmts


# ---------------------------------------------------------------------------
# _expr_to_stmts  dispatch
# ---------------------------------------------------------------------------


def _estmts_let(n: LeanLet) -> list[PyStmt]:
    if n.is_rec and n.params:
        inner = _expr_to_stmts(n.body)
        raw_names = [p.name for p in n.params]
        clean_names = _dedup_names(raw_names)
        params = [(clean_names[i], None, None) for i, p in enumerate(n.params)]
        func_body = _expr_to_stmts(n.value)
        return [
            PyFunctionDef(
                name=_sanitize_identifier(n.name),
                args=params,
                return_type=None,
                body=func_body,
            )
        ] + inner
    inner = _expr_to_stmts(n.body)
    val = _expr_to_py(n.value)
    if n.pattern is not None:
        return [PyAssign(target=_pattern_target(n.pattern), value=val)] + inner
    if n.params:
        args = _dedup_names([p.name for p in n.params])
        val = PyLambda(args=[(a, None) for a in args], body=val)
    return [PyAssign(target=PyName(_sanitize_identifier(n.name)), value=val)] + inner


def _pattern_target(node: LeanExpr) -> PyExpr:
    """Turn a let-destructuring pattern into a Python assignment target."""
    if isinstance(node, LeanTupleLit):
        return PyTuple(elts=[_pattern_target(e) for e in node.elts])
    if isinstance(node, LeanTypeSpec):
        return _pattern_target(node.expr)
    if isinstance(node, LeanIdent):
        return PyName(_sanitize_identifier(node.name))
    return PyName("_")


def _estmts_have(n: LeanHave) -> list[PyStmt]:
    inner = _expr_to_stmts(n.body)
    val = _expr_to_py(n.value)
    return [
        PyAssign(target=PyName(_sanitize_identifier(n.name or "_")), value=val)
    ] + inner


def _estmts_if(n: LeanIf) -> list[PyStmt]:
    test = _expr_to_py(n.cond)
    then_stmts = _expr_to_stmts(n.then_expr)
    else_stmts = _expr_to_stmts(n.else_expr) if n.else_expr else []
    return [PyIf(test=test, body=then_stmts, orelse=else_stmts)]


def _is_structural_pattern(pat: LeanPattern) -> bool:
    """True for list and tuple patterns, which Python can match directly."""
    return isinstance(pat, LeanPatternCtor) and pat.name in (
        "List.nil",
        "List.cons",
        "Prod.mk",
    )


def _split_list_pattern(
    pat: LeanPattern,
) -> tuple[list[LeanPattern], LeanPattern | None]:
    """Split ``a :: b :: t`` into ``([a, b], t)``; the tail is None if closed."""
    elts = []
    while isinstance(pat, LeanPatternCtor) and pat.name == "List.cons":
        head, pat = pat.patterns
        elts.append(head)
    if isinstance(pat, LeanPatternCtor) and pat.name == "List.nil":
        return elts, None
    return elts, pat


def _estmts_match(n: LeanMatch) -> list[PyStmt]:
    subject = _expr_to_py(n.expr)
    cases = []
    guard_counter = 0
    for arm in n.arms:
        pat = arm.pattern
        body = _expr_to_stmts(arm.rhs)
        if not body:
            body = [PyPass()]
        # Bare names in Python match/case are capture variables, not constant
        # patterns. Use guards for constructors parsed as LeanPatternIdent
        # or empty-arity LeanPatternCtor (except known Python constants).
        ctor_name = None
        if _is_structural_pattern(pat):
            cases.append(
                PyMatchCase(pattern=_pattern_to_expr(pat), guard=None, body=body)
            )
            continue
        if isinstance(pat, LeanPatternCtor):
            ctor_name = _sanitize_identifier(pat.name)
        elif isinstance(pat, LeanPatternIdent):
            ctor_name = _sanitize_identifier(pat.name)
        if ctor_name:
            if ctor_name == "none":
                cases.append(PyMatchCase(pattern=PyName("None"), guard=None, body=body))
            elif ctor_name in ("true", "false"):
                cases.append(
                    PyMatchCase(
                        pattern=PyConstant(value=ctor_name == "true"),
                        guard=None,
                        body=body,
                    )
                )
            else:
                gv = f"_c{guard_counter}"
                guard_counter += 1
                gd = PyCompare(
                    left=PyName(gv), ops=["=="], comparators=[PyName(id=ctor_name)]
                )
                cases.append(PyMatchCase(pattern=PyName(gv), guard=gd, body=body))
        else:
            pat_expr = _pattern_to_expr(pat)
            cases.append(PyMatchCase(pattern=pat_expr, guard=None, body=body))
    if not cases:
        return [PyPass()]
    return [PyMatch(subject=subject, cases=cases)]


_EXPR_TO_STMTS = {
    LeanLet: _estmts_let,
    LeanHave: _estmts_have,
    LeanIf: _estmts_if,
    LeanMatch: _estmts_match,
    LeanLambda: lambda n: [PyReturn(value=_expr_to_py(n))],
    LeanUnit: lambda _: [PyReturn(value=None)],
}


def _expr_to_stmts(node: LeanExpr) -> list[PyStmt]:
    if (
        isinstance(node, LeanApp)
        and isinstance(node.func, LeanApp)
        and isinstance(node.func.func, LeanIdent)
        and node.func.func.name == "for_in"
    ):
        return [
            PyFor(
                target=PyName("_"),
                iter=_expr_to_py(node.func.arg),
                body=_expr_to_stmts(node.arg),
            )
        ]

    handler = _EXPR_TO_STMTS.get(type(node))
    if handler:
        return handler(node)

    py_expr = _expr_to_py(node)
    if isinstance(py_expr, PyName) and py_expr.id == "true":
        return [PyReturn(value=PyConstant(True))]
    if isinstance(py_expr, PyName) and py_expr.id == "false":
        return [PyReturn(value=PyConstant(False))]
    return [PyReturn(value=py_expr)]


def _collect_app_args(node: LeanApp) -> tuple[list[LeanExpr], LeanExpr]:
    args = []
    current = node
    while isinstance(current, LeanApp):
        func = current.func
        arg = current.arg
        if isinstance(func, LeanIdent) and func.name in ("List.cons", "Prod.mk"):
            break
        if (
            isinstance(func, LeanApp)
            and isinstance(func.func, LeanIdent)
            and func.func.name == "Prod.mk"
        ):
            break
        args.insert(0, arg)
        if isinstance(func, LeanApp):
            current = func
        else:
            return args, func
    return args, current


# ---------------------------------------------------------------------------
# _expr_to_py  dispatch
# ---------------------------------------------------------------------------


def _expr_py_ident(n: LeanIdent) -> PyExpr:
    if n.name == "none":
        return PyConstant(None)
    if n.name == "true":
        return PyConstant(True)
    if n.name == "false":
        return PyConstant(False)
    return PyName(id=_sanitize_identifier(n.name))


def _expr_py_app(n: LeanApp) -> PyExpr:
    if isinstance(n.func, LeanIdent) and n.func.name == "List.cons":
        if isinstance(n.arg, LeanListLit):
            return PyList(elts=[_expr_to_py(e) for e in n.arg.elts])
        if isinstance(n.arg, LeanIdent) and n.arg.name == "List.nil":
            return PyList(elts=[_expr_to_py(n.func)])
        return PyList(elts=[_expr_to_py(n.func), _expr_to_py(n.arg)])
    if (
        isinstance(n.func, LeanApp)
        and isinstance(n.func.func, LeanIdent)
        and n.func.func.name == "Prod.mk"
    ):
        left = _expr_to_py(n.func.arg)
        right = _expr_to_py(n.arg)
        if isinstance(left, PyTuple):
            return PyTuple(elts=left.elts + [right])
        return PyTuple(elts=[left, right])
    args, func = _collect_app_args(n)
    py_args = [_expr_to_py(a) for a in args]
    if isinstance(func, LeanProj):
        target = _proj_target(func)
        if target[0] == "method":
            # generalized field notation: `e.f a b` is `T.f e a b`
            return _method_call(target, py_args)
        return PyCall(func=target[1], args=py_args, kwargs=[])
    return PyCall(func=_expr_to_py(func), args=py_args, kwargs=[])


def _dotted_path(n: LeanExpr) -> list[str] | None:
    """`A.B.c` as ["A", "B", "c"] when the root is a non-local identifier."""
    if isinstance(n, LeanIdent):
        return None if n.name in _CTX.locals else n.name.split(".")
    if isinstance(n, LeanProj) and not n.field.isdigit():
        base = _dotted_path(n.expr)
        return None if base is None else base + [n.field]
    return None


# ("value", expr) or ("method", func, receiver[, module def name])
_ProjTarget = tuple[Any, ...]


def _method_call(target: _ProjTarget, args: list[PyExpr]) -> PyExpr:
    """Call `f(receiver, *args)`; partially apply a module def given too few args."""
    _, fn, receiver = target[:3]
    call_args = [receiver] + args
    if len(target) == 4:
        missing = _CTX.explicit.get(target[3], [])[len(call_args) :]
        if missing:
            names = _dedup_names(missing)
            rest = [PyName(a) for a in names]
            return PyLambda(
                args=[(a, None) for a in names],
                body=PyCall(func=fn, args=call_args + rest, kwargs=[]),
            )
    return PyCall(func=fn, args=call_args, kwargs=[])


def _proj_target(n: LeanProj) -> _ProjTarget:
    """Decide how to render a projection.

    Returns ("value", expr, None) for a complete expression, or
    ("method", func, receiver) when `e.f` is generalized field notation,
    i.e. `f(e)`.
    """
    if n.field.isdigit():
        # anonymous-constructor projection: `p.1` is the first component
        sub = PySubscript(value=_expr_to_py(n.expr), slice=PyConstant(int(n.field) - 1))
        return ("value", sub, None)
    if n.field == "val" and not _is_struct_field(n):
        # Subtype/Fin `.val`: proofs are erased, the value is the value itself
        return ("value", _expr_to_py(n.expr), None)
    if n.field == "property" and not _is_struct_field(n):
        return ("value", PyConstant(True), None)
    path = _dotted_path(n)
    if path is not None and path[0][:1].isupper():
        dotted = ".".join(path)
        if dotted in _CTX.defs:
            return ("value", PyName(_sanitize_identifier(dotted)), None)
        expr: PyExpr = PyName(_sanitize_identifier(path[0]))
        for part in path[1:]:
            expr = PyAttribute(value=expr, attr=_sanitize_identifier(part))
        return ("value", expr, None)
    receiver = _expr_to_py(n.expr)
    if isinstance(n.expr, LeanIdent):
        ty = _CTX.local_types.get(n.expr.name)
        if ty is not None and n.field in _CTX.structs.get(ty, set()):
            attr = PyAttribute(value=receiver, attr=_sanitize_identifier(n.field))
            return ("value", attr, None)
        if ty is not None and f"{ty}.{n.field}" in _CTX.defs:
            fn = PyName(_sanitize_identifier(f"{ty}.{n.field}"))
            return ("method", fn, receiver, f"{ty}.{n.field}")
    return ("method", PyName(_sanitize_identifier(n.field)), receiver)


def _is_struct_field(n: LeanProj) -> bool:
    if not isinstance(n.expr, LeanIdent):
        return False
    ty = _CTX.local_types.get(n.expr.name)
    return ty is not None and n.field in _CTX.structs.get(ty, set())


def _erase_subtype_proof(value: LeanExpr | None) -> LeanExpr | None:
    """`⟨v, proof⟩ : {x // P}` becomes `v` (also at the end of a `let` chain)."""
    if isinstance(value, LeanTupleLit) and len(value.elts) == 2:
        return value.elts[0]
    if isinstance(value, (LeanLet, LeanHave)):
        return dataclasses.replace(value, body=_erase_subtype_proof(value.body))
    return value


def _expr_py_proj(n: LeanProj) -> PyExpr:
    target = _proj_target(n)
    if target[0] == "method":
        return _method_call(target, [])
    return target[1]


def _quant_lambda(params: list[LeanParam], body: LeanExpr) -> PyLambda:
    names = _dedup_names([p.name for p in params])
    return PyLambda(args=[(a, None) for a in names], body=_expr_to_py(body))


def _expr_py_let(n: LeanLet) -> PyExpr:
    """A `let` in expression position: `(lambda x: body)(value)`."""
    value = _expr_to_py(n.value)
    if n.pattern is not None:
        names = _dedup_names(_pattern_idents(n.pattern) or ["_"])
        fn = PyLambda(args=[(a, None) for a in names], body=_expr_to_py(n.body))
        return PyCall(func=fn, args=[PyStarred(value=value)], kwargs=[])
    if n.params:
        args = _dedup_names([p.name for p in n.params])
        value = PyLambda(args=[(a, None) for a in args], body=value)
    fn = PyLambda(args=[(_sanitize_identifier(n.name), None)], body=_expr_to_py(n.body))
    return PyCall(func=fn, args=[value], kwargs=[])


def _expr_py_struct_inst(n: LeanStructInst) -> PyExpr:
    kwargs = [(_sanitize_identifier(f), _expr_to_py(v)) for f, v in n.fields]
    if n.source is not None:
        return PyCall(
            func=PyAttribute(value=PyName("dataclasses"), attr="replace"),
            args=[_expr_to_py(n.source)],
            kwargs=kwargs,
        )
    func = PyName(_sanitize_identifier(n.struct_name) if n.struct_name else "dict")
    return PyCall(func=func, args=[], kwargs=kwargs)


_OP_MAP = {
    "+": "+",
    "-": "-",
    "*": "*",
    "/": "//",
    "%": "%",
    "=": "==",
    "==": "==",
    "!=": "!=",
    "≠": "!=",
    "<": "<",
    ">": ">",
    "<=": "<=",
    ">=": ">=",
    "≤": "<=",
    "≥": ">=",
    "&&": "and",
    "||": "or",
    "∧": "and",
    "∨": "or",
    "↔": "==",
    "::": "::",
    "|>": "|>",
    "^": "**",
    "++": "+",
    "∈": "in",
    "∉": "not_in",
    "⊆": "issubset",
    "⊇": "issuperset",
    "⊂": "issubset",
    "⊃": "issuperset",
    "∪": "|",
    "∩": "&",
    "∖": "-",
    "×": "*",
    "⊓": "meet",
    "⊔": "join",
    "⊤": "top",
    "⊥": "bot",
    "∘": "compose",
    "⊗": "tensor",
    "⊕": "oplus",
    "⊞": "oplus",
    "⊡": "boxdot",
    "⊚": "circ",
    "⊛": "ast",
    "⊠": "boxtimes",
    "∗": "*",
    "⋆": "*",
    "⨯": "*",
    "∥": "parallel",
    "†": "dagger",
    "•": "bullet",
    "·": "cdot",
    "′": "prime",
    "∇": "nabla",
    "∂": "partial",
    "∑": "sum",
    "∏": "prod",
    "∫": "integral",
    "√": "sqrt",
    "∞": "inf",
    "⌊": "floor",
    "⌈": "ceil",
    "⌋": "rfloor",
    "⌉": "rceil",
    "◁": "triangleleft",
    "▷": "triangleright",
    "⋈": "bowtie",
    "⋊": "rtimes",
    "⋉": "ltimes",
    "⋀": "big_and",
    "⋁": "big_or",
    "⋂": "big_inter",
    "⋃": "big_union",
    "⨁": "big_oplus",
    "⨂": "big_otimes",
    "⨿": "coproduct",
    "⋄": "diamond",
    "△": "triangle",
    "◻": "square",
    "◾": "square",
    "□": "square",
    "✶": "star",
    "⬝": "dot",
    "∙": "bullet",
    "⋮": "vellip",
    "⋯": "cdots",
}

_UNARY_OP_MAP = {
    "¬": "not",
    "-": "-",
    "+": "+",
    "~": "~",
    "not": "not",
}


_PY_BINOPS = frozenset(
    {
        "+",
        "-",
        "*",
        "/",
        "%",
        "**",
        "//",
        "<<",
        ">>",
        "&",
        "|",
        "^",
        "@",
        "==",
        "!=",
        "<",
        ">",
        "<=",
        ">=",
        "in",
        "and",
        "or",
        "is",
    }
)


def _expr_py_binop(n: LeanBinOp) -> PyExpr:
    left = _expr_to_py(n.left)
    right = _expr_to_py(n.right)
    if n.op == ">>=":
        return PyCall(func=PyName("bind"), args=[left, right], kwargs=[])
    if n.op == "|>":
        return PyCall(func=right, args=[left], kwargs=[])
    py_op = "/" if n.is_true_div else _OP_MAP.get(n.op)
    if py_op is not None:
        if py_op == "::":
            if isinstance(right, PyList):
                return PyList(elts=[left] + right.elts)
            return PyBinOp(left=PyList(elts=[left]), op="+", right=right)
        if py_op == "not_in":
            return PyCall(func=PyName("not_in"), args=[left, right], kwargs=[])
        if py_op in _PY_BINOPS:
            return PyBinOp(left=left, op=py_op, right=right)
        return PyCall(func=PyName(py_op), args=[left, right], kwargs=[])
    # Flat Unicode operator as function call
    op_name = f"op_{'_'.join(f'u{ord(c):04X}' for c in n.op)}"
    return PyCall(func=PyName(op_name), args=[left, right], kwargs=[])


def _expr_py_lambda(n: LeanLambda) -> PyExpr:
    raw_names = [p.name for p in n.params]
    clean_names = _dedup_names(raw_names)
    params = [(clean_names[i], None) for i, p in enumerate(n.params)]
    return PyLambda(args=params, body=_expr_to_py(n.body))


def _expr_py_typearrow(n: LeanTypeArrow) -> PyExpr:
    """`P → Q` between propositions is implication: `not P or Q`.

    A dependent binder on the left (`(x : T) → ...`) is a function type, which
    has no value-level meaning in Python.
    """
    if isinstance(n.from_type, LeanTypeSpec):
        return PyName("Any")
    return PyBinOp(
        left=PyUnaryOp(op="not", operand=_expr_to_py(n.from_type)),
        op="or",
        right=_expr_to_py(n.to_type),
    )


def _expr_py_if(n: LeanIf) -> PyExpr:
    test = _expr_to_py(n.cond)
    then_expr = _expr_to_py(n.then_expr)
    else_expr = _expr_to_py(n.else_expr) if n.else_expr else PyConstant(None)
    return PyIfExp(test=test, body=then_expr, orelse=else_expr)


def _index(subject: PyExpr, i: int) -> PyExpr:
    return PySubscript(value=subject, slice=PyConstant(i))


def _subpatterns(pat: LeanPattern, subject: PyExpr) -> list[tuple[LeanPattern, PyExpr]]:
    """Pair each part of a structural pattern with the expression it matches."""
    if isinstance(pat, LeanPatternCtor) and pat.name == "Prod.mk":
        return [(p, _index(subject, i)) for i, p in enumerate(pat.patterns)]
    elts, tail = _split_list_pattern(pat)
    parts = [(p, _index(subject, i)) for i, p in enumerate(elts)]
    if tail is not None:
        rest = PySlice(lower=PyConstant(len(elts)), upper=None, step=None)
        parts.append((tail, PySubscript(value=subject, slice=rest)))
    return parts


def _pattern_test(pat: LeanPattern, subject: PyExpr) -> PyExpr | None:
    """Condition for *subject* to match *pat*; None if it always does."""
    if isinstance(pat, (LeanPatternIdent, LeanPatternWild)):
        return None
    if not _is_structural_pattern(pat):
        value = _pattern_to_expr(pat)
        return PyBinOp(left=subject, op="==", right=value)
    test: PyExpr | None = None
    if pat.name != "Prod.mk":
        elts, tail = _split_list_pattern(pat)
        test = PyBinOp(
            left=PyCall(func=PyName("len"), args=[subject], kwargs=[]),
            op="==" if tail is None else ">=",
            right=PyConstant(len(elts)),
        )
    for sub, value in _subpatterns(pat, subject):
        sub_test = _pattern_test(sub, value)
        if sub_test is not None:
            test = PyBinOp(left=test, op="and", right=sub_test) if test else sub_test
    return test


def _bind_pattern(pat: LeanPattern, subject: PyExpr, body: PyExpr) -> PyExpr:
    """Give *body* the names bound by *pat*, by applying a lambda."""
    names: list[str] = []
    values: list[PyExpr] = []

    def collect(p: LeanPattern, value: PyExpr) -> None:
        if isinstance(p, LeanPatternIdent):
            names.append(_sanitize_identifier(p.name))
            values.append(value)
        elif _is_structural_pattern(p):
            for sub, sub_value in _subpatterns(p, value):
                collect(sub, sub_value)

    collect(pat, subject)
    if not names:
        return body
    func = PyLambda(args=[(name, None) for name in names], body=body)
    return PyCall(func=func, args=values, kwargs=[])


def _expr_py_match(n: LeanMatch) -> PyExpr:
    """Convert a LeanMatch used as a sub-expression into a ternary chain."""
    subject = _expr_to_py(n.expr)
    if not n.arms:
        return PyConstant(None)
    # Start with the last arm as the default value
    result: PyExpr = _expr_to_py(n.arms[-1].rhs)
    if _is_structural_pattern(n.arms[-1].pattern):
        result = _bind_pattern(n.arms[-1].pattern, subject, result)
    for arm in reversed(n.arms[:-1]):
        pat = arm.pattern
        body = _expr_to_py(arm.rhs)
        if isinstance(pat, LeanPatternWild):
            result = body
        elif _is_structural_pattern(pat):
            test = _pattern_test(pat, subject)
            body = _bind_pattern(pat, subject, body)
            result = PyIfExp(test=test, body=body, orelse=result) if test else body
        elif isinstance(pat, LeanPatternNum):
            cond: PyExpr = PyCompare(
                left=subject, ops=["=="], comparators=[PyConstant(pat.value)]
            )
            result = PyIfExp(test=cond, body=body, orelse=result)
        elif isinstance(pat, LeanPatternCtor) and pat.name in ("true", "false"):
            cond = (
                subject if pat.name == "true" else PyUnaryOp(op="not", operand=subject)
            )
            result = PyIfExp(test=cond, body=body, orelse=result)
        elif isinstance(pat, LeanPatternCtor) and pat.name == "none":
            cond: PyExpr = PyCompare(
                left=subject, ops=["=="], comparators=[PyName("None")]
            )
            result = PyIfExp(test=cond, body=body, orelse=result)
        elif isinstance(pat, LeanPatternIdent):
            cond = PyCompare(
                left=subject,
                ops=["=="],
                comparators=[PyName(id=_sanitize_identifier(pat.name))],
            )
            result = PyIfExp(test=cond, body=body, orelse=result)
        else:
            continue
    return result


_EXPR_TO_PY = {
    LeanIdent: _expr_py_ident,
    LeanNum: lambda n: PyConstant(value=n.value),
    LeanFloat: lambda n: PyConstant(value=n.value),
    LeanString: lambda n: PyConstant(value=n.value),
    LeanChar: lambda n: PyConstant(value=n.value),
    LeanBool: lambda n: PyConstant(value=n.value),
    LeanUnit: lambda _: PyConstant(None),
    LeanHole: lambda _: PyName("_"),
    LeanSort: lambda _: PyName("type"),
    LeanApp: _expr_py_app,
    LeanBinOp: _expr_py_binop,
    LeanUnaryOp: lambda n: PyUnaryOp(
        op=_UNARY_OP_MAP.get(n.op, n.op), operand=_expr_to_py(n.operand)
    ),
    LeanLambda: _expr_py_lambda,
    LeanForall: lambda n: PyCall(
        func=PyName("forall_"), args=[_quant_lambda(n.params, n.body)], kwargs=[]
    ),
    LeanExists: lambda n: PyCall(
        func=PyName("exists_"), args=[_quant_lambda(n.params, n.body)], kwargs=[]
    ),
    LeanSigma: lambda _: PyName("tuple"),
    LeanSubtype: lambda n: _lean_type_to_py(n.type),
    LeanIndex: lambda n: PySubscript(
        value=_expr_to_py(n.expr), slice=_expr_to_py(n.index)
    ),
    LeanTypeArrow: _expr_py_typearrow,
    LeanTypeSpec: lambda n: _expr_to_py(n.expr),
    LeanIf: _expr_py_if,
    LeanLet: _expr_py_let,
    LeanProj: _expr_py_proj,
    LeanListLit: lambda n: PyList(elts=[_expr_to_py(e) for e in n.elts]),
    LeanTupleLit: lambda n: PyTuple(elts=[_expr_to_py(e) for e in n.elts]),
    LeanStructInst: _expr_py_struct_inst,
    LeanMatch: _expr_py_match,
    LeanDo: lambda n: (
        _expr_to_py(n.last) if not n.stmts and n.last else PyName("do_block")
    ),
    LeanCalc: lambda _: PyName("calc_block"),
    LeanBy: lambda _: PyName("by_block"),
    LeanNamedArg: lambda n: _expr_to_py(n.value),
}


def _expr_to_py(node: LeanExpr) -> PyExpr:
    if node is None:
        return PyConstant(None)
    handler = _EXPR_TO_PY.get(type(node))
    if handler:
        return handler(node)
    return PyName("unknown")


def _pattern_to_expr(node: LeanPattern) -> PyExpr:
    if isinstance(node, LeanPatternIdent):
        name = _sanitize_identifier(node.name)
        if name == "none":
            return PyName("None")
        return PyName(id=name)
    elif isinstance(node, LeanPatternWild):
        return PyName(id="_")
    elif isinstance(node, LeanPatternNum):
        return PyConstant(value=node.value)
    elif isinstance(node, LeanPatternCtor):
        if node.name == "Prod.mk":
            return PyTuple(elts=[_pattern_to_expr(p) for p in node.patterns])
        if _is_structural_pattern(node):
            pats, tail = _split_list_pattern(node)
            elts = [_pattern_to_expr(p) for p in pats]
            if tail is not None:
                elts.append(PyStarred(value=_pattern_to_expr(tail)))
            return PyList(elts=elts)
        name = _sanitize_identifier(node.name)
        if name == "none":
            return PyName("None")
        if name in ("true", "false"):
            return PyConstant(value=name == "true")
        return PyName(id=name)
    elif isinstance(node, LeanPatternOr):
        if node.patterns:
            return PyMatchOr(patterns=[_pattern_to_expr(p) for p in node.patterns])
        return PyName(id="_")
    return PyName(id="_")


# ---------------------------------------------------------------------------
# _lean_type_to_py  dispatch
# ---------------------------------------------------------------------------


def _type_py_ident(n: LeanIdent) -> PyExpr:
    if n.name in _LEAN_TYPE_TO_PY:
        return _LEAN_TYPE_TO_PY[n.name]
    if n.name in _type_vars:
        return PyName("Any")
    return PyName(id=_sanitize_identifier(n.name))


def _type_py_app(n: LeanApp) -> PyExpr:
    if isinstance(n.func, LeanIdent):
        base = n.func.name
        arg = (
            _lean_type_to_py(n.arg)
            if not isinstance(n.arg, LeanHole)
            else PyName("Any")
        )
        if base == "List":
            return PySubscript(value=PyName("list"), slice=arg)
        if base == "Option":
            return PySubscript(value=PyName("Optional"), slice=arg)
        if base == "HashMap":
            return PySubscript(value=PyName("dict"), slice=PyName("Any"))
        if base == "Set":
            return PySubscript(value=PyName("set"), slice=arg)
        if base == "Prod":
            return PyTuple(elts=[PyName("Any"), PyName("Any")])
        return PySubscript(value=PyName(_sanitize_identifier(base)), slice=arg)
    return PyName("Any")


_TYPE_TO_PY = {
    LeanIdent: _type_py_ident,
    LeanApp: _type_py_app,
    LeanTypeArrow: lambda _: PyName("Any"),
    LeanSigma: lambda _: PyName("tuple"),
    LeanSubtype: lambda n: _lean_type_to_py(n.type),
    LeanSort: lambda _: PyName("Any"),
    LeanHole: lambda _: PyName("Any"),
}


def _lean_type_to_py(node: LeanExpr) -> PyExpr:
    if node is None:
        return PyName("Any")
    handler = _TYPE_TO_PY.get(type(node))
    if handler:
        return handler(node)
    return PyName("Any")
