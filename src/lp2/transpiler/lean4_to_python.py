import dataclasses
import keyword
import unicodedata
from collections.abc import Callable
from typing import Any

from lp2.ast.lean4_ast import *
from lp2.ast.python_ast import *
from lp2.codegen.lean_printer import (
    print_binder,
    print_expr,
    print_inductive,
    print_instance_head,
    print_signature,
    print_structure,
)
from lp2.transpiler.lean_division import resolve_division
from lp2.transpiler.lean_runtime import (
    ALIAS,
    DEFAULT,
    UNSUPPORTED,
    is_library_method,
    runtime_prelude,
)


class _Ctx:
    """Module-wide facts used to choose how projections are rendered."""

    def __init__(self) -> None:
        self.defs: set[str] = set()  # dotted def names defined in the module
        self.explicit: dict[str, list[str]] = {}  # def name -> explicit params
        self.structs: dict[str, set[str]] = {}  # structure name -> field names
        self.locals: set[str] = set()  # names bound in the current def
        self.local_types: dict[str, str] = {}  # param name -> head type name
        self.local_arity: dict[str, int] = {}  # function param -> argument count
        self.theorems: set[str] = set()
        self.predicates: set[str] = set()  # defs whose result is a `Prop`
        self.qualified: dict[str, str] = {}  # `Ns.f` -> `f`, as emitted
        self.needs_implicit: set[str] = set()  # defs computing with a `{n : Nat}`
        self.ctors: set[str] = set()  # constructors of inductive types
        # def name -> `variable`s added to it, which its own recursive calls omit
        self.section_args: dict[str, list[str]] = {}
        self.current_def = ""
        self.fresh = 0


_CTX = _Ctx()


def _fresh(prefix: str) -> str:
    _CTX.fresh += 1
    return f"_{prefix}{_CTX.fresh}"


def _unsupported(what: str) -> PyExpr:
    """An expression that raises when evaluated, instead of a wrong value."""
    return PyCall(func=PyName(UNSUPPORTED), args=[PyConstant(what)], kwargs=[])


def _identifier_char(c: str) -> str:
    if c.isascii():
        return {"?": "_opt", "!": "_bang"}.get(c, c if c.isalnum() else "_")
    plain = unicodedata.normalize("NFKC", c)  # subscripts: `x₁` is `x1`
    return plain if f"_{plain}".isidentifier() else "_"


def _sanitize_identifier(name: str) -> str:
    result = "".join(_identifier_char(c) for c in name)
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
    "Prop": PyName("bool"),
    "String": PyName("str"),
    "Char": PyName("str"),
    "Unit": PyName("None"),
    "List": PyName("list"),
    "Option": PyName("Optional"),
    "Prod": PyName("tuple"),
    "HashMap": PyName("dict"),
    "Set": PyName("set"),
}


# Starts a comment with Lean source that Python cannot express, such as the
# types of a definition. `marked_python_to_lean` reads it back.
MARKER = "lean:"


def _marker(lines: list[str]) -> list[PyStmt]:
    return [PyComment(lines=[f"{MARKER} {line}" for line in lines])] if lines else []


def signature_of(node: LeanDef) -> LeanDef:
    """The definition without its value, or without a theorem's statement.

    The quantified variables of a statement become parameters in Python, so
    they stay, as in ``theorem t (a : Nat) : ∀ (b : Nat), _``.
    """
    if not (node.is_theorem or node.is_lemma):
        return dataclasses.replace(node, value=None)
    taken = {p.name for p in node.params}
    lifted: list[LeanParam] = []
    every: list[LeanParam] = []

    def add(p: LeanParam) -> None:
        every.append(p)
        if p.name not in taken:
            taken.add(p.name)
            lifted.append(p)

    _lift_foralls(node.return_type, add)
    statement = _outline(node.return_type)
    if len(lifted) != len(every) or len(quantified_in(statement)) != len(every):
        statement = LeanForall(lifted, LeanHole()) if lifted else LeanHole()
    return dataclasses.replace(node, return_type=statement, value=None)


def _outline(statement: LeanExpr | None) -> LeanExpr:
    """The leading `∀`s, with `_` for the hypotheses between and the rest."""
    if isinstance(statement, LeanForall):
        return LeanForall(statement.params, _outline(statement.body))
    if isinstance(statement, LeanTypeArrow):
        rest = _outline(statement.to_type)
        if not isinstance(rest, LeanHole):
            return LeanTypeArrow(LeanHole(), rest)
    return LeanHole()


def quantified_in(outline: LeanExpr | None) -> list[LeanParam]:
    if isinstance(outline, LeanForall):
        return outline.params + quantified_in(outline.body)
    if isinstance(outline, LeanTypeArrow):
        return quantified_in(outline.to_type)
    return []


def _record(node: LeanCommand) -> list[str]:
    """The lines of Lean to keep in a comment above the translation of *node*."""
    try:
        if isinstance(node, LeanDef):
            if isinstance(node.return_type, LeanForall) and not (
                node.is_theorem or node.is_lemma
            ):
                return []
            return [print_signature(signature_of(node))]
        if isinstance(node, (LeanStructure, LeanClass)):
            return print_structure(node)
        if isinstance(node, LeanInductive):
            return print_inductive(node)
        if isinstance(node, LeanInstance):
            return [print_instance_head(node)]
        if isinstance(node, LeanAxiom):
            head = "".join(f" {print_binder(p)}" for p in node.params)
            return [f"axiom {node.name}{head} : {print_expr(node.type)}"]
        if isinstance(node, LeanExample):
            return ["#eval"]
    except ValueError:
        pass  # a type lp2 cannot print: the Python annotations have to do
    return []


def _cmd_to_stmts(node: LeanCommand) -> list[PyStmt]:
    """Convert a command to zero or more Python statements.

    Handles sections and namespaces by inlining their children
    (directory structure replaces the namespace wrapping).
    """
    if isinstance(node, (LeanSection, LeanNamespace)):
        result: list[PyStmt] = []
        for c in node.commands:
            result.extend(_cmd_to_stmts(c))
        if isinstance(node, LeanNamespace):
            start = _marker([f"namespace {node.name}"])
            return start + result + _marker([f"end {node.name}"])
        return result
    stmt = _cmd_to_stmt(node)
    return [*_marker(_record(node)), stmt] if stmt is not None else []


def _collect_module_names(cmds: list[LeanCommand], namespace: str = "") -> None:
    for c in cmds:
        if isinstance(c, LeanNamespace):
            _collect_module_names(c.commands, f"{namespace}{c.name}.")
        elif isinstance(c, LeanSection):
            _collect_module_names(c.commands, namespace)
        elif isinstance(c, LeanDef):
            _CTX.defs.add(c.name)
            _CTX.qualified[namespace + c.name] = c.name
            if any(_is_implicit_value(p) for p in c.params):
                _CTX.needs_implicit.add(c.name)
            _CTX.explicit[c.name] = [p.name for p in c.params if p.explicit]
            if c.return_type == LeanIdent("Prop"):
                _CTX.predicates.add(c.name)
            if c.is_theorem or c.is_lemma:
                _CTX.theorems.add(c.name)
        elif isinstance(c, LeanInductive):
            _CTX.ctors |= {ctor.name for ctor in c.constructors}
        elif isinstance(c, (LeanStructure, LeanClass)):
            _CTX.structs[c.name] = {f.name for f in c.fields}


def _free_names(node: object) -> set[str]:
    """Every identifier that occurs in a Lean AST."""
    if isinstance(node, LeanIdent):
        return {node.name}
    if isinstance(node, (list, tuple)):
        return set().union(*(_free_names(x) for x in node))
    if isinstance(node, LeanNode):
        return set().union(*(_free_names(v) for v in vars(node).values()))
    return set()


def _used_variables(node: LeanDef, variables: list[LeanParam]) -> list[LeanParam]:
    """The section variables that Lean adds to a definition, in order."""
    used = _free_names([node.params, node.return_type])
    if not (node.is_theorem or node.is_lemma):
        used |= _free_names(node.value)
    used -= {p.name for p in node.params}
    chosen: list[LeanParam] = []
    for p in reversed(variables):
        if p.name in used and all(p.name != c.name for c in chosen):
            chosen.insert(0, p)
            used |= _free_names(p.type)
    # `[BEq α]` has no name to look for: it comes along with `α`
    names = {p.name for p in chosen}
    every = {p.name for p in variables if not p.is_inst}

    def is_chosen(p: LeanParam) -> bool:
        needs = _free_names(p.type) & every
        return p.is_inst and bool(needs) and needs <= names

    return [p for p in variables if is_chosen(p) or any(p is c for c in chosen)]


def _add_section_variables(
    cmds: list[LeanCommand], variables: list[LeanParam]
) -> list[LeanCommand]:
    """Make each `variable` an ordinary parameter of the definitions using it."""
    result: list[LeanCommand] = []
    for c in cmds:
        if isinstance(c, LeanVariable):
            variables = variables + c.params
        elif isinstance(c, LeanSection):
            inner = _add_section_variables(c.commands, variables + c.params)
            c = dataclasses.replace(c, commands=inner)
        elif isinstance(c, LeanNamespace):
            inner = _add_section_variables(c.commands, variables)
            c = dataclasses.replace(c, commands=inner)
        elif isinstance(c, LeanDef):
            added = _used_variables(c, variables)
            _CTX.section_args[c.name] = [p.name for p in added if p.explicit]
            c = dataclasses.replace(c, params=added + c.params)
        result.append(c)
    return result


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
        commands = _add_section_variables(node.body, [])
        _collect_module_names(commands)
        body: list[PyStmt] = []
        for imp in node.imports:
            body.append(PyImport(names=[imp]))
        for cmd in commands:
            body.extend(_cmd_to_stmts(cmd))
        # Prepend typing imports for Any/Optional fallback type annotations
        # Lazy annotations: Lean types such as `Fin n` refer to parameters
        header: list[PyStmt] = [
            PyImport(names=["__future__.annotations"]),
            PyImport(names=["typing.Any", "typing.Optional"]),
        ]
        if _has_structure(node.body):
            header.append(PyImport(names=["dataclasses.dataclass"]))
        return PyModule(body=header + runtime_prelude(body) + body)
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
    elif isinstance(node, LeanPatternIdent) and _ctor_name(node) is None:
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
    if isinstance(expr, LeanTypeArrow) and not isinstance(expr.from_type, LeanTypeSpec):
        # `p → ∀ x, q x` holds for all x exactly when `∀ x, p → q x` does
        return dataclasses.replace(expr, to_type=_lift_foralls(expr.to_type, add_param))
    return expr


_PROP_OPS = frozenset(
    {"=", "==", "≠", "!=", "<", ">", "≤", "≥", "∈", "∉", "∧", "∨", "&&", "||", "↔"}
)


def is_proposition(typ: LeanExpr | None, predicates: set[str]) -> bool:
    """True for the type of a hypothesis such as ``(h : x < y)``."""
    if isinstance(typ, LeanBinOp):
        return typ.op in _PROP_OPS
    if isinstance(typ, LeanTypeArrow):
        return is_proposition(typ.to_type, predicates)
    if isinstance(typ, LeanUnaryOp):
        return typ.op == "¬"
    is_quantified = isinstance(typ, (LeanForall, LeanExists))
    return is_quantified or _head_name(typ) in predicates


def _is_proposition(typ: LeanExpr | None) -> bool:
    return is_proposition(typ, _CTX.predicates)


def _arrow_arity(typ: LeanExpr | None) -> int:
    count = 0
    while isinstance(typ, LeanTypeArrow):
        count += 1
        typ = typ.to_type
    return count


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


def _is_implicit_value(p: LeanParam) -> bool:
    return not (p.explicit or p.is_inst or _is_implicit_type(p))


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
    _CTX.local_arity = {p.name: _arrow_arity(p.type) for p in node.params}
    _CTX.current_def = node.name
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
    hypotheses = [p.type for p in params if p.type and _is_proposition(p.type)]

    def add_param(fp: LeanParam) -> None:
        if fp.name not in existing_names and not (fp.is_inst or _is_implicit_type(fp)):
            py_ann = _lean_type_to_py(fp.type) if fp.type else None
            py_args_raw.append((fp.name, py_ann, None))
            existing_names.add(fp.name)
            if fp.type and _is_proposition(fp.type):
                hypotheses.append(fp.type)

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
            # The statement only has to hold where its hypotheses do
            for hypothesis in reversed(hypotheses):
                return_type_expr = LeanTypeArrow(hypothesis, return_type_expr)
            body = _expr_to_stmts(return_type_expr)
        else:
            body = [PyPass()]
        py_return = PyName("bool") if return_type_expr else None
    elif node.value and isinstance(node.value, LeanBy) and return_type_expr:
        body = _expr_to_stmts(return_type_expr)
        py_return = PyName("bool")
    else:
        py_return = _lean_type_to_py(return_type_expr) if return_type_expr else None
        if node.value:
            body = _expr_to_stmts(node.value)
        else:
            body = [PyReturn(value=_unsupported(f"{node.name} has no definition"))]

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
    if n.params:
        _CTX.local_arity[n.name] = len(n.params)
        inner = _expr_to_stmts(n.body)
        raw_names = [p.name for p in n.params]
        clean_names = _dedup_names(raw_names)
        params = [(clean_names[i], None, None) for i, p in enumerate(n.params)]
        func_body = _expr_to_stmts(n.value)
        return [
            *_marker(_record_let(n)),
            PyFunctionDef(
                name=_sanitize_identifier(n.name),
                args=params,
                return_type=None,
                body=func_body,
            ),
        ] + inner
    inner = _expr_to_stmts(n.body)
    val = _expr_to_py(n.value)
    if n.pattern is not None:
        return [PyAssign(target=_pattern_target(n.pattern), value=val)] + inner
    assign = PyAssign(target=PyName(_sanitize_identifier(n.name)), value=val)
    return [*(_marker(_record_let(n)) if n.type else []), assign, *inner]


def _record_let(n: LeanLet) -> list[str]:
    try:
        head = print_signature(LeanDef(n.name, n.params, n.type, None))
    except ValueError:
        return []
    return [f"let{' rec' if n.is_rec else ''} {head.removeprefix('def ')}"]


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
    if isinstance(n.value, LeanBy):
        return inner  # a proof, which the body cannot compute with
    val = _expr_to_py(n.value)
    return [
        PyAssign(target=PyName(_sanitize_identifier(n.name or "_")), value=val)
    ] + inner


def _estmts_if(n: LeanIf) -> list[PyStmt]:
    test = _expr_to_py(n.cond)
    then_stmts = _expr_to_stmts(n.then_expr)
    else_stmts = _expr_to_stmts(n.else_expr) if n.else_expr else []
    return [PyIf(test=test, body=then_stmts, orelse=else_stmts)]


def _split_list_pattern(
    pat: LeanPattern,
) -> tuple[list[LeanPattern], LeanPattern | None]:
    """Split ``a :: b :: t`` into ``([a, b], t)``; the tail is None if closed."""
    elts = []
    while isinstance(pat, LeanPatternCtor) and _ctor_name(pat) == "List.cons":
        head, pat = pat.patterns
        elts.append(head)
    if _ctor_name(pat) == "List.nil":
        return elts, None
    return elts, pat


_CTOR_CONSTANTS = {"none": None, "true": True, "false": False, "Nat.zero": 0}
_CTOR_ARITY = {
    "none": 0,
    "true": 0,
    "false": 0,
    "Nat.zero": 0,
    "List.nil": 0,
    "some": 1,
    "Nat.succ": 1,
    "List.cons": 2,
}


def _ctor_name(pat: LeanPattern) -> str | None:
    """Constructor matched by *pat*, or None if it is a variable or literal.

    Library constructors get one spelling: `.some` and `Option.some` are `some`.
    """
    if isinstance(pat, LeanPatternIdent):
        args = 0
    elif isinstance(pat, LeanPatternCtor):
        args = len(pat.patterns)
        if pat.name == "Prod.mk":
            return pat.name
    else:
        return None
    for name, arity in _CTOR_ARITY.items():
        short = name.rpartition(".")[2]
        spellings = (name, f".{short}", f"Option.{short}", f"Bool.{short}")
        if arity == args and pat.name in spellings:
            return name
    is_variable = (
        isinstance(pat, LeanPatternIdent)
        and "." not in pat.name
        and pat.name not in _CTX.ctors
    )
    return None if is_variable else pat.name


def _split_succ(pat: LeanPattern) -> tuple[int, LeanPattern]:
    """Split ``n + 2`` into ``(2, n)``."""
    offset = 0
    while isinstance(pat, LeanPatternCtor) and _ctor_name(pat) == "Nat.succ":
        offset += 1
        pat = pat.patterns[0]
    return offset, pat


def _ctor_value(name: str) -> PyExpr:
    """The value of a user-defined constructor without arguments."""
    head, *fields = name.split(".")
    expr: LeanExpr = LeanIdent(head) if head else LeanHole()
    for part in fields:
        expr = LeanProj(expr=expr, field=part)
    return _expr_to_py(expr) if head else _unsupported(f"constructor {name}")


class _CasePattern:
    """One Lean pattern as a Python ``case`` pattern.

    What Python patterns cannot express becomes a guard (``some x`` must not
    match None) or an assignment before the body (``n + 1`` binds ``n``).
    """

    def __init__(self, pat: LeanPattern, used_later: set[str]) -> None:
        self.guards: list[PyExpr] = []
        self.binds: list[PyStmt] = []
        self.captures: list[tuple[str, PyName]] = []
        self.pattern = self._convert(pat)
        self.guard = _conjunction(self.guards)
        if self.guard is not None:
            self._protect(used_later)

    def _protect(self, used_later: set[str]) -> None:
        """Python keeps the captures of a case whose guard fails.

        So a name that later arms use is only assigned once the guard holds.
        """
        for name, capture in self.captures:
            if name in used_later:
                target = PyName(capture.id)
                capture.id = _fresh("p")  # also renames it in the guard
                self.binds.append(PyAssign(target=target, value=capture))

    def _convert(self, pat: LeanPattern) -> PyExpr:
        ctor = _ctor_name(pat)
        if ctor is not None:
            return self._convert_ctor(pat, ctor)
        if isinstance(pat, LeanPatternIdent):
            capture = PyName(_sanitize_identifier(pat.name))
            self.captures.append((pat.name, capture))
            return capture
        if isinstance(pat, (LeanPatternNum, LeanPatternLit)):
            return PyConstant(value=pat.value)
        if isinstance(pat, LeanPatternOr) and pat.patterns:
            return PyMatchOr(patterns=[self._convert(p) for p in pat.patterns])
        return PyName("_")

    def _convert_ctor(self, pat: LeanPattern, ctor: str) -> PyExpr:
        if ctor in _CTOR_CONSTANTS:
            return PyConstant(_CTOR_CONSTANTS[ctor])
        args = pat.patterns if isinstance(pat, LeanPatternCtor) else []
        if ctor == "Prod.mk":
            return PyTuple(elts=[self._convert(p) for p in args])
        if ctor in ("List.nil", "List.cons"):
            return self._convert_list(pat)
        if ctor == "some":
            return self._convert_some(args[0])
        if ctor == "Nat.succ":
            return self._convert_succ(pat)
        # A user-defined constructor: bare names in `case` are captures, so
        # compare in a guard.
        name = PyName(_fresh("c"))
        if args:
            self.guards.append(_unsupported(f"constructor pattern {ctor}"))
        else:
            self.guards.append(
                PyCompare(left=name, ops=["=="], comparators=[_ctor_value(ctor)])
            )
        return name

    def _convert_list(self, pat: LeanPattern) -> PyExpr:
        pats, tail = _split_list_pattern(pat)
        elts = [self._convert(p) for p in pats]
        if tail is not None:
            rest = self._convert(tail)
            if not isinstance(rest, PyName):
                self.guards.append(_unsupported("pattern on the tail of a list"))
                rest = PyName("_")
            elts.append(PyStarred(value=rest))
        return PyList(elts=elts)

    def _convert_some(self, inner: LeanPattern) -> PyExpr:
        result = self._convert(inner)
        if isinstance(result, PyName):
            if result.id == "_":
                result = PyName(_fresh("v"))
            test = PyCompare(result, ["is not"], [PyConstant(None)])
            self.guards.insert(0, test)
        return result

    def _convert_succ(self, pat: LeanPattern) -> PyExpr:
        offset, inner = _split_succ(pat)
        if isinstance(inner, LeanPatternNum):
            return PyConstant(inner.value + offset)
        whole = PyName(_fresh("n"))
        self.guards.append(PyBinOp(left=whole, op=">=", right=PyConstant(offset)))
        if isinstance(inner, LeanPatternIdent):
            target = PyName(_sanitize_identifier(inner.name))
            value = PyBinOp(left=whole, op="-", right=PyConstant(offset))
            self.binds.append(PyAssign(target=target, value=value))
        elif not isinstance(inner, LeanPatternWild):
            self.guards.append(_unsupported("pattern under a successor"))
        return whole


def _conjunction(tests: list[PyExpr]) -> PyExpr | None:
    result: PyExpr | None = None
    for test in tests:
        result = test if result is None else PyBinOp(left=result, op="and", right=test)
    return result


def _estmts_match(n: LeanMatch) -> list[PyStmt]:
    cases = []
    for i, arm in enumerate(n.arms):
        used_later = _free_names([later.rhs for later in n.arms[i + 1 :]])
        case = _CasePattern(arm.pattern, used_later)
        body = [*case.binds, *_expr_to_stmts(arm.rhs)]
        cases.append(PyMatchCase(pattern=case.pattern, guard=case.guard, body=body))
        if case.guard is None and isinstance(case.pattern, PyName):
            break  # Python rejects cases after one that always matches
    if not cases:
        return [PyReturn(value=_unsupported("match without arms"))]
    return [PyMatch(subject=_expr_to_py(n.expr), cases=cases)]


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
    if n.name in _CTX.locals:
        return PyName(id=_sanitize_identifier(n.name))
    if _is_module_function(n.name):
        return _call_definition(n.name, [])
    if n.name == "none":
        return PyConstant(None)
    if n.name == "true":
        return PyConstant(True)
    if n.name == "false":
        return PyConstant(False)
    if n.name in ("True", "False"):
        return PyConstant(n.name == "True")
    if n.name == "default":
        return PyCall(func=PyName(DEFAULT), args=[], kwargs=[])
    if n.name in _IDENTITY:
        return PyLambda(args=[("x", None)], body=PyName("x"))
    return PyName(id=_sanitize_identifier(n.name))


# Functions that return their argument unchanged in Python
_IDENTITY = frozenset({"some", "id", "decide"})


def _is_module_function(name: str) -> bool:
    return name in _CTX.explicit and name not in _CTX.theorems


def _apply(func: PyExpr, args: list[PyExpr], arity: int) -> PyExpr:
    """Apply a curried Lean function to a Python function of *arity* arguments."""
    if len(args) < arity:
        if not args:
            return func
        partial = PyAttribute(value=PyName("functools"), attr="partial")
        return PyCall(func=partial, args=[func, *args], kwargs=[])
    result = PyCall(func=func, args=args[:arity], kwargs=[])
    if len(args) > arity:
        return PyCall(func=result, args=args[arity:], kwargs=[])
    return result


def _call_definition(name: str, args: list[PyExpr]) -> PyExpr:
    if name == _CTX.current_def:
        section_args = _CTX.section_args.get(name, [])
        args = [PyName(_sanitize_identifier(a)) for a in section_args] + args
    if name in _CTX.needs_implicit:
        # Lean infers this argument from the types, which are gone here
        return _unsupported(f"implicit argument of {name}")
    func = PyName(_sanitize_identifier(name))
    return _apply(func, args, len(_CTX.explicit[name]))


def _call_ident(name: str, args: list[PyExpr]) -> PyExpr:
    if name in _CTX.locals:
        arity = _CTX.local_arity.get(name, 0) or len(args)
        return _apply(PyName(_sanitize_identifier(name)), args, arity)
    if _is_module_function(name):
        return _call_definition(name, args)
    if name in _IDENTITY:
        value, *rest = args
        return PyCall(func=value, args=rest, kwargs=[]) if rest else value
    if name == "not" and len(args) == 1:
        return PyUnaryOp(op="not", operand=args[0])
    if name == "toString":
        return PyCall(func=_builtin("str"), args=args, kwargs=[])
    return PyCall(func=_expr_to_py(LeanIdent(name)), args=args, kwargs=[])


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
        definition = _definition(func)
        if definition is not None:
            return _call_definition(definition, py_args)
        target = _proj_target(func)
        if target[0] == "method":
            # generalized field notation: `e.f a b` is `T.f e a b`
            return _method_call(target, py_args)
        return PyCall(func=target[1], args=py_args, kwargs=[])
    if isinstance(func, LeanIdent):
        return _call_ident(func.name, py_args)
    return PyCall(func=_expr_to_py(func), args=py_args, kwargs=[])


def _dotted_path(n: LeanExpr) -> list[str] | None:
    """`A.B.c` as ["A", "B", "c"] when the root is a non-local identifier."""
    if isinstance(n, LeanIdent):
        return None if n.name in _CTX.locals else n.name.split(".")
    if isinstance(n, LeanProj) and not n.field.isdigit():
        base = _dotted_path(n.expr)
        return None if base is None else base + [n.field]
    return None


def _definition(n: LeanExpr) -> str | None:
    """The module function that a dotted name such as `Ns.f` refers to."""
    path = _dotted_path(n)
    if path is None:
        return None
    dotted = ".".join(path)
    name = dotted if dotted in _CTX.defs else _CTX.qualified.get(dotted, dotted)
    return name if _is_module_function(name) else None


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
    definition = _definition(n)
    if definition is not None:
        return ("value", _call_definition(definition, []), None)
    path = _dotted_path(n)
    is_constant = _definition(n.expr) is not None  # `K.length` with `def K`
    if path is not None and path[0][:1].isupper() and not is_constant:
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
    return ("method", _library_method(n), receiver)


_LIBRARY_TYPES = frozenset({"List", "Array", "Option", "Prod", "Nat", "Int", "String"})
_OPTION_METHODS = frozenset({"getD", "isSome", "isNone", "get_bang"})


def _library_method(n: LeanProj) -> PyExpr:
    """The function for a method of a library type, or of an unknown one."""
    name = _sanitize_identifier(n.field)
    if not is_library_method(name):
        return PyName(name)
    typ = _CTX.local_types.get(n.expr.name) if isinstance(n.expr, LeanIdent) else None
    if typ == "Option" and name not in _OPTION_METHODS:
        return _unsupported(f"Option.{n.field}")  # `map` is the one of lists
    if name in _CTX.locals or (name in _CTX.defs and typ in _LIBRARY_TYPES):
        return PyName(ALIAS + name)
    return PyName(name)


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


def _bound_condition(node: LeanForall | LeanExists) -> LeanExpr | None:
    """`c` in `∀ x, c → p` and in `∃ x, c ∧ p`."""
    body = node.body
    if isinstance(node, LeanForall):
        return body.from_type if isinstance(body, LeanTypeArrow) else None
    while isinstance(body, LeanBinOp) and _OP_MAP.get(body.op) == "and":
        body = body.left
    return body


def _finite_domain(node: LeanForall | LeanExists) -> PyExpr | None:
    """The values to try for `x ∈ s`, or for `x < n` and `x ≤ n` on `Nat`."""
    cond = _bound_condition(node)
    if len(node.params) != 1 or not isinstance(cond, LeanBinOp):
        return None
    var = node.params[0]
    if cond.left != LeanIdent(var.name) or var.name in _free_names(cond.right):
        return None
    op = _OP_MAP.get(cond.op)
    limit = _expr_to_py(cond.right)
    if op == "in":
        return limit
    typ = _head_name(var.type)
    if typ is None and isinstance(cond.right, LeanIdent):
        typ = _CTX.local_types.get(cond.right.name)
    if op not in ("<", "<=") or typ not in ("Nat", "ℕ"):
        return None
    if op == "<=":
        limit = PyBinOp(left=limit, op="+", right=PyConstant(1))
    return PyCall(func=_builtin("range"), args=[limit], kwargs=[])


def _quantifier(func: str, node: LeanForall | LeanExists) -> PyExpr:
    args: list[PyExpr] = [_quant_lambda(node.params, node.body)]
    domain = _finite_domain(node)
    if domain is not None:
        args.append(domain)
    return PyCall(func=PyName(func), args=args, kwargs=[])


def _builtin(name: str) -> PyExpr:
    """A Python builtin, qualified if the Lean source uses its name."""
    if name in _CTX.locals or name in _CTX.defs:
        return PyAttribute(value=PyName("builtins"), attr=name)
    return PyName(name)


def _expr_py_let(n: LeanLet) -> PyExpr:
    """A `let` in expression position: `(lambda x: body)(value)`."""
    if n.is_rec:
        return _unsupported("let rec inside an expression")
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
    "^^^": "^",
    "&&&": "&",
    "|||": "|",
    "<<<": "<<",
    ">>>": ">>",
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
    if n.op == "|>":
        return _expr_to_py(LeanApp(func=n.right, arg=n.left))
    if n.op == "<|":
        return _expr_to_py(LeanApp(func=n.left, arg=n.right))
    left = _expr_to_py(n.left)
    right = _expr_to_py(n.right)
    if n.op == ">>=":
        return PyCall(func=PyName("bind"), args=[left, right], kwargs=[])
    py_op = "/" if n.is_true_div else _OP_MAP.get(n.op)
    if py_op is not None:
        if py_op == "::":
            if isinstance(right, PyList):
                return PyList(elts=[left] + right.elts)
            return PyBinOp(left=PyList(elts=[left]), op="+", right=right)
        if py_op == "not_in":
            member = PyBinOp(left=left, op="in", right=right)
            return PyUnaryOp(op="not", operand=member)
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


class _ExprPattern:
    """One Lean pattern matched against *subject* without a ``match`` statement.

    ``tests`` are the conditions for a match, ``binds`` the names it defines.
    """

    def __init__(self, pat: LeanPattern, subject: PyExpr) -> None:
        self.tests: list[PyExpr] = []
        self.binds: list[tuple[str, PyExpr]] = []
        self._visit(pat, subject)
        self.test = _conjunction(self.tests)

    def bind(self, body: PyExpr) -> PyExpr:
        """Give *body* the names of the pattern, by applying a lambda."""
        if not self.binds:
            return body
        func = PyLambda(args=[(name, None) for name, _ in self.binds], body=body)
        return PyCall(func=func, args=[v for _, v in self.binds], kwargs=[])

    def _compare(self, left: PyExpr, op: str, right: object) -> None:
        self.tests.append(PyCompare(left, [op], [PyConstant(right)]))

    def _visit(self, pat: LeanPattern, subject: PyExpr) -> None:
        ctor = _ctor_name(pat)
        if ctor is not None:
            self._visit_ctor(pat, ctor, subject)
        elif isinstance(pat, LeanPatternIdent):
            self.binds.append((_sanitize_identifier(pat.name), subject))
        elif isinstance(pat, (LeanPatternNum, LeanPatternLit)):
            self._compare(subject, "==", pat.value)
        elif isinstance(pat, LeanPatternOr):
            self._visit_or(pat, subject)

    def _visit_or(self, pat: LeanPatternOr, subject: PyExpr) -> None:
        result: PyExpr | None = None
        for p in pat.patterns:
            option = _ExprPattern(p, subject)
            if option.binds:
                self.tests.append(_unsupported("alternatives that bind names"))
                return
            if option.test is None:
                return  # this alternative always matches
            if result is None:
                result = option.test
            else:
                result = PyBinOp(left=result, op="or", right=option.test)
        if result is not None:
            self.tests.append(result)

    def _visit_ctor(self, pat: LeanPattern, ctor: str, subject: PyExpr) -> None:
        args = pat.patterns if isinstance(pat, LeanPatternCtor) else []
        if ctor == "none":
            self._compare(subject, "is", None)
        elif ctor in ("true", "false"):
            negated = PyUnaryOp(op="not", operand=subject)
            self.tests.append(subject if ctor == "true" else negated)
        elif ctor == "Nat.zero":
            self._compare(subject, "==", 0)
        elif ctor == "some":
            self._compare(subject, "is not", None)
            self._visit(args[0], subject)
        elif ctor == "Prod.mk":
            for i, p in enumerate(args):
                self._visit(p, _index(subject, i))
        elif ctor == "Nat.succ":
            offset, inner = _split_succ(pat)
            self._compare(subject, ">=", offset)
            self._visit(inner, PyBinOp(subject, "-", PyConstant(offset)))
        elif ctor in ("List.nil", "List.cons"):
            elts, tail = _split_list_pattern(pat)
            size = PyCall(func=_builtin("len"), args=[subject], kwargs=[])
            self._compare(size, "==" if tail is None else ">=", len(elts))
            for i, p in enumerate(elts):
                self._visit(p, _index(subject, i))
            if tail is not None:
                rest = PySlice(lower=PyConstant(len(elts)), upper=None, step=None)
                self._visit(tail, PySubscript(value=subject, slice=rest))
        elif args:
            self.tests.append(_unsupported(f"constructor pattern {ctor}"))
        else:
            self.tests.append(PyCompare(subject, ["=="], [_ctor_value(ctor)]))


def _expr_py_match(n: LeanMatch) -> PyExpr:
    """Convert a LeanMatch used as a sub-expression into a ternary chain."""
    if not n.arms:
        return _unsupported("match without arms")
    scrutinee = _expr_to_py(n.expr)
    subject = scrutinee if isinstance(scrutinee, PyName) else PyName(_fresh("s"))
    result: PyExpr | None = None
    for arm in reversed(n.arms):
        pattern = _ExprPattern(arm.pattern, subject)
        body = pattern.bind(_expr_to_py(arm.rhs))
        # Lean matches are exhaustive, so the last arm needs no test
        if result is None or pattern.test is None:
            result = body
        else:
            result = PyIfExp(test=pattern.test, body=body, orelse=result)
    if subject is scrutinee:
        return result
    func = PyLambda(args=[(subject.id, None)], body=result)
    return PyCall(func=func, args=[scrutinee], kwargs=[])


_EXPR_TO_PY = {
    LeanIdent: _expr_py_ident,
    LeanNum: lambda n: PyConstant(value=n.value),
    LeanFloat: lambda n: PyConstant(value=n.value),
    LeanString: lambda n: PyConstant(value=n.value),
    LeanChar: lambda n: PyConstant(value=n.value),
    LeanBool: lambda n: PyConstant(value=n.value),
    LeanUnit: lambda _: PyConstant(None),
    LeanHole: lambda _: _unsupported("_") if "_" in _CTX.locals else PyName("_"),
    LeanSort: lambda _: PyName("type"),
    LeanApp: _expr_py_app,
    LeanBinOp: _expr_py_binop,
    LeanUnaryOp: lambda n: PyUnaryOp(
        op=_UNARY_OP_MAP.get(n.op, n.op), operand=_expr_to_py(n.operand)
    ),
    LeanLambda: _expr_py_lambda,
    LeanForall: lambda n: _quantifier("forall_", n),
    LeanExists: lambda n: _quantifier("exists_", n),
    LeanSigma: lambda _: PyName("tuple"),
    LeanSubtype: lambda n: _lean_type_to_py(n.type),
    LeanIndex: lambda n: PySubscript(
        value=_expr_to_py(n.expr), slice=_expr_to_py(n.index)
    ),
    LeanTypeArrow: _expr_py_typearrow,
    LeanTypeSpec: lambda n: _expr_to_py(n.expr),
    LeanIf: _expr_py_if,
    LeanLet: _expr_py_let,
    LeanHave: lambda n: _expr_to_py(n.body),
    LeanProj: _expr_py_proj,
    LeanListLit: lambda n: PyList(elts=[_expr_to_py(e) for e in n.elts]),
    LeanTupleLit: lambda n: PyTuple(elts=[_expr_to_py(e) for e in n.elts]),
    LeanStructInst: _expr_py_struct_inst,
    LeanMatch: _expr_py_match,
    LeanDo: lambda n: (
        _expr_to_py(n.last) if not n.stmts and n.last else _unsupported("do")
    ),
    LeanCalc: lambda _: _unsupported("calc"),
    LeanBy: lambda _: _unsupported("by"),
    LeanNamedArg: lambda n: _expr_to_py(n.value),
}


def _expr_to_py(node: LeanExpr) -> PyExpr:
    if node is None:
        return PyConstant(None)
    handler = _EXPR_TO_PY.get(type(node))
    if handler:
        return handler(node)
    return PyName("unknown")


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
