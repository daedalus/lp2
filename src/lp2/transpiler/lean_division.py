"""Decide, per ``/`` in a Lean AST, between Python's ``/`` and ``//``.

Lean overloads ``/``: it is integer division on ``Nat``/``Int`` and true division
on ``Float``, ``Rat``, ``ℝ``, or any other field. Python needs the two spelled
differently, so this pass infers operand types from the binders and signatures in
the module and sets ``LeanBinOp.is_true_div`` where the operands are not integers.

Like Lean's elaborator, a whole arithmetic expression shares one type: in
``x + n / 2`` with ``x : Float`` and ``n : Nat``, the division is on ``Float``.
Where no type can be inferred, ``/`` keeps its integer reading.
"""

from lp2.ast.lean4_ast import *

_Env = dict[str, LeanExpr | None]

_ARITH = frozenset({"+", "-", "*", "/", "%"})
_COMPARE = frozenset({"=", "==", "≠", "!=", "<", ">", "≤", "≥", "<=", ">="})

_INT_TYPES = frozenset(
    {"Nat", "Int", "ℕ", "ℤ", "Fin", "BitVec", "USize", "ISize"}
    | {f"{sign}Int{bits}" for sign in ("U", "") for bits in (8, 16, 32, 64)}
)
_NOT_A_TYPE = frozenset({"_", "Type", "Prop", "Sort"})

_FLOAT = LeanIdent("Float")
_NAT = LeanIdent("Nat")
_INT = LeanIdent("Int")
_BOOL = LeanIdent("Bool")

# Result types of library functions, by final name component
_RESULT_BY_METHOD = {
    "toFloat": _FLOAT,
    "toReal": LeanIdent("ℝ"),
    "toRat": LeanIdent("Rat"),
    "toNat": _NAT,
    "natAbs": _NAT,
    "length": _NAT,
    "size": _NAT,
    "toInt": _INT,
}
# Otherwise functions in these namespaces return the type they are named after
_RESULT_BY_NAMESPACE = {
    "Float": _FLOAT,
    "Real": LeanIdent("ℝ"),
    "Rat": LeanIdent("Rat"),
    "Nat": _NAT,
    "Int": _INT,
}


def _numeric(typ: LeanExpr | None) -> LeanExpr | None:
    """Return *typ* if it can be the type of a number, else None."""
    head = typ
    while isinstance(head, LeanApp):
        head = head.func
    if isinstance(head, LeanIdent) and head.name not in _NOT_A_TYPE:
        return typ
    return None


def _is_integer(typ: LeanExpr) -> bool:
    while isinstance(typ, LeanApp):
        typ = typ.func
    return isinstance(typ, LeanIdent) and typ.name in _INT_TYPES


def _join(*types: LeanExpr | None) -> LeanExpr | None:
    """The type operands are coerced to: a non-integer type wins over an integer."""
    known = [t for t in map(_numeric, types) if t is not None]
    return next((t for t in known if not _is_integer(t)), known[0] if known else None)


def _elem_type(typ: LeanExpr | None) -> LeanExpr | None:
    if (
        isinstance(typ, LeanApp)
        and isinstance(typ.func, LeanIdent)
        and typ.func.name in ("List", "Array", "Option")
    ):
        return typ.arg
    return None


def _signature(params: list[LeanParam], result: LeanExpr | None) -> LeanExpr | None:
    """Curried type of a definition, without its implicit arguments."""
    typ = result if result is not None else LeanHole()
    for p in reversed([p for p in params if p.explicit]):
        typ = LeanTypeArrow(from_type=p.type or LeanHole(), to_type=typ)
    return typ


def _dotted_name(node: LeanExpr) -> str | None:
    if isinstance(node, LeanIdent):
        return node.name
    if isinstance(node, LeanProj):
        base = _dotted_name(node.expr)
        return f"{base}.{node.field}" if base else None
    return None


def _flatten_app(node: LeanExpr) -> tuple[LeanExpr, list[LeanExpr]]:
    args: list[LeanExpr] = []
    while isinstance(node, LeanApp):
        args.insert(0, node.arg)
        node = node.func
    return node, args


class _DivisionResolver:
    # ---- Commands ----

    def declare(self, cmds: list[LeanNode], env: _Env, prefix: str = "") -> None:
        """Record every signature first, so uses may precede definitions."""
        for cmd in cmds:
            if isinstance(cmd, LeanDef):
                env[prefix + cmd.name] = env[cmd.name] = _signature(
                    cmd.params, cmd.return_type
                )
            elif isinstance(cmd, LeanAxiom):
                env[prefix + cmd.name] = _signature(cmd.params, cmd.type)
            elif isinstance(cmd, LeanNamespace):
                self.declare(cmd.commands, env, f"{prefix}{cmd.name}.")
            elif isinstance(cmd, LeanSection):
                self.declare(cmd.commands, env, prefix)

    def commands(self, cmds: list[LeanNode], env: _Env) -> None:
        env = dict(env)  # `variable` lasts until the end of the enclosing scope
        for cmd in cmds:
            if isinstance(cmd, LeanVariable):
                env = self.bind(cmd.params, env)
            elif isinstance(cmd, LeanDef):
                inner = self.bind(cmd.params, env)
                self.visit(cmd.return_type, inner)
                result = cmd.return_type
                while isinstance(result, LeanForall):
                    inner = self.bind(result.params, inner)
                    result = result.body
                self.visit(cmd.value, inner, result)
            elif isinstance(cmd, LeanExample):
                self.visit(cmd.expr, env)
            elif isinstance(cmd, LeanSection):
                self.commands(cmd.commands, self.bind(cmd.params, env))
            elif isinstance(cmd, LeanNamespace):
                self.commands(cmd.commands, env)

    def bind(self, params: list[LeanParam], env: _Env) -> _Env:
        env = dict(env)
        for p in params:
            self.visit(p.default, env, p.type)
            env[p.name] = p.type
        return env

    def bind_pattern(self, pat: LeanPattern, typ: LeanExpr | None, env: _Env) -> _Env:
        env = dict(env)
        if isinstance(pat, LeanPatternIdent):
            env[pat.name] = typ
        elif isinstance(pat, LeanPatternCtor):
            if pat.name == "List.cons" and len(pat.patterns) == 2:
                subtypes = [_elem_type(typ), typ]
            elif pat.name == "Prod.mk" and isinstance(typ, LeanTupleLit):
                subtypes = list(typ.elts)
            elif pat.name in ("some", "Option.some"):
                subtypes = [_elem_type(typ)]
            elif pat.name == "Nat.succ":
                subtypes = [_NAT]
            else:
                subtypes = []
            subtypes += [None] * (len(pat.patterns) - len(subtypes))
            for sub, subtype in zip(pat.patterns, subtypes):
                env = self.bind_pattern(sub, subtype, env)
        return env

    # ---- Inference ----

    def infer(self, node: LeanExpr | None, env: _Env) -> LeanExpr | None:
        """Type of *node*, or None if unknown (as for an untyped numeral)."""
        if isinstance(node, LeanFloat):
            return _FLOAT
        if isinstance(node, LeanTypeSpec):
            return node.type
        if isinstance(node, LeanTupleLit):
            # A tuple of types: the columns of a match on several values
            return LeanTupleLit([self.infer(e, env) for e in node.elts])
        if isinstance(node, LeanUnaryOp):
            return self.infer(node.operand, env)
        if isinstance(node, LeanBinOp):
            if node.op in _ARITH:
                return _join(self.infer(node.left, env), self.infer(node.right, env))
            if node.op == "^":
                return self.infer(node.left, env)
            if node.op == "++":
                return self.infer(node.left, env) or self.infer(node.right, env)
            if node.op == "::":
                return self.infer(node.right, env)
            return _BOOL if node.op in _COMPARE else None
        if isinstance(node, LeanIf):
            return self.infer(node.then_expr, env) or self.infer(node.else_expr, env)
        if isinstance(node, LeanLet):
            return self.infer(node.body, self.bind_let(node, env))
        if isinstance(node, LeanMatch):
            scrutinee = self.infer(node.expr, env)
            for arm in node.arms:
                typ = self.infer(
                    arm.rhs, self.bind_pattern(arm.pattern, scrutinee, env)
                )
                if typ is not None:
                    return typ
            return None
        if isinstance(node, (LeanIdent, LeanProj, LeanApp)):
            return self.infer_app(node, env)
        return None

    def infer_app(self, node: LeanExpr, env: _Env) -> LeanExpr | None:
        head, args = _flatten_app(node)
        name = _dotted_name(head)
        if name is not None and name in env:
            typ = env[name]
            for arg in args:
                if isinstance(arg, LeanNamedArg):
                    continue
                if not isinstance(typ, LeanTypeArrow):
                    return None
                typ = typ.to_type
            return None if isinstance(typ, LeanHole) else typ
        if isinstance(head, LeanProj):
            if head.field in _RESULT_BY_METHOD:
                return _RESULT_BY_METHOD[head.field]
            if isinstance(head.expr, LeanIdent) and head.field != "cast":
                return _RESULT_BY_NAMESPACE.get(head.expr.name)
        return None

    def bind_let(self, node: LeanLet, env: _Env) -> _Env:
        env = dict(env)
        if node.params:
            env[node.name] = _signature(node.params, node.type)
        elif node.type is not None:
            env[node.name] = node.type
        else:
            env[node.name] = self.infer(node.value, env)
        return env

    # ---- Marking ----

    def visit(
        self, node: LeanNode | None, env: _Env, expected: LeanExpr | None = None
    ) -> None:
        if node is None:
            return
        if isinstance(node, LeanBinOp):
            self.visit_binop(node, env, expected)
        elif isinstance(node, LeanUnaryOp):
            self.visit(node.operand, env, expected)
        elif isinstance(node, LeanApp):
            head, args = _flatten_app(node)
            self.visit(head, env)
            typ = env.get(_dotted_name(head) or "")
            for arg in args:
                param = None
                if isinstance(typ, LeanTypeArrow) and not isinstance(arg, LeanNamedArg):
                    param, typ = typ.from_type, typ.to_type
                self.visit(arg, env, param)
        elif isinstance(node, LeanTypeSpec):
            self.visit(node.expr, env, node.type)
        elif isinstance(node, LeanIf):
            self.visit(node.cond, env)
            self.visit(node.then_expr, env, expected)
            self.visit(node.else_expr, env, expected)
        elif isinstance(node, LeanLet):
            inner = self.bind_let(node, env)
            value_env = self.bind(node.params, inner if node.is_rec else env)
            self.visit(node.value, value_env, node.type)
            self.visit(node.body, inner, expected)
        elif isinstance(node, LeanMatch):
            self.visit(node.expr, env)
            scrutinee = self.infer(node.expr, env)
            for arm in node.arms:
                self.visit(
                    arm.rhs, self.bind_pattern(arm.pattern, scrutinee, env), expected
                )
        elif isinstance(node, LeanLambda):
            inner = dict(env)
            for p in node.params:
                param = None
                if isinstance(expected, LeanTypeArrow):
                    param, expected = expected.from_type, expected.to_type
                else:
                    expected = None
                inner[p.name] = p.type or param
            self.visit(node.body, inner, expected)
        elif isinstance(node, LeanForall):
            self.visit(node.body, self.bind(node.params, env))
        elif isinstance(node, LeanListLit):
            elem = _elem_type(expected) or _join(
                *(self.infer(e, env) for e in node.elts)
            )
            for e in node.elts:
                self.visit(e, env, elem)
        elif isinstance(node, LeanDo):
            env = dict(env)
            for stmt in node.stmts:
                self.visit(getattr(stmt, "value", None), env)
                if isinstance(stmt, LeanDoLet):
                    env[stmt.name] = self.infer(stmt.value, env)
            self.visit(node.last, env)
        else:
            self.visit_children(node, env)

    def visit_children(self, node: LeanNode, env: _Env) -> None:
        for value in vars(node).values():
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, tuple):  # struct instance: (field, value)
                    item = item[-1]
                if isinstance(item, LeanNode):
                    self.visit(item, env)

    def visit_binop(
        self, node: LeanBinOp, env: _Env, expected: LeanExpr | None
    ) -> None:
        if node.op in _ARITH or node.op in _COMPARE:
            left, right = self.infer(node.left, env), self.infer(node.right, env)
            # A comparison's own type (Bool, Prop) says nothing about its operands
            typ = _join(left, right, expected if node.op in _ARITH else None)
            if node.op == "/":
                node.is_true_div = typ is not None and not _is_integer(typ)
            self.visit(node.left, env, typ)
            self.visit(node.right, env, typ)
        elif node.op == "^":
            # The exponent has its own type: in `x ^ (1 / 2)` it is a Nat
            self.visit(node.left, env, expected)
            self.visit(node.right, env)
        elif node.op == "::":
            self.visit(node.left, env, _elem_type(expected or self.infer(node, env)))
            self.visit(node.right, env, expected)
        elif node.op == "++":
            self.visit(node.left, env, expected)
            self.visit(node.right, env, expected)
        else:
            self.visit(node.left, env)
            self.visit(node.right, env)


def resolve_division(module: LeanModule) -> None:
    """Set ``is_true_div`` on every ``/`` in *module*, in place."""
    resolver = _DivisionResolver()
    env: _Env = {}
    resolver.declare(module.body, env)
    resolver.commands(module.body, env)
