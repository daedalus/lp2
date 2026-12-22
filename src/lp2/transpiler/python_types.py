"""Lean types of the local variables of a Python function.

Loops become recursive functions in Lean, whose parameters need types. Python
code rarely annotates local variables, so they are inferred from annotations and
from what is assigned.
"""

from collections.abc import Callable

from lp2.ast.lean4_ast import *
from lp2.ast.python_ast import *

Types = dict[str, LeanExpr]

NAT = LeanIdent("Nat")
FLOAT = LeanIdent("Float")
BOOL = LeanIdent("Bool")
STRING = LeanIdent("String")

# Functions of `math` whose result is an integer; the others return a float
_INTEGER_MATH = frozenset(
    {"ceil", "comb", "factorial", "floor", "gcd", "isqrt", "lcm", "perm"}
)


def list_of(elem: LeanExpr | None) -> LeanExpr:
    return LeanApp(func=LeanIdent("List"), arg=elem or LeanHole())


def element_type(typ: LeanExpr | None) -> LeanExpr | None:
    if (
        isinstance(typ, LeanApp)
        and typ.func == LeanIdent("List")
        and not isinstance(typ.arg, LeanHole)
    ):
        return typ.arg
    return None


def join(a: LeanExpr | None, b: LeanExpr | None) -> LeanExpr | None:
    """The type of a variable that holds both an *a* and a *b*."""
    if a is None or b is None:
        return a or b
    if a == list_of(None) or (a == NAT and b == FLOAT):
        return b
    return a


class TypeInference:
    def __init__(
        self, functions: Types, annotation: Callable[[PyExpr], LeanExpr]
    ) -> None:
        self.functions = functions  # result types of the module's functions
        self.annotation = annotation  # translates a Python annotation

    def infer(self, node: PyExpr | None, types: Types) -> LeanExpr | None:
        """Type of *node*, or None if unknown."""
        if isinstance(node, PyConstant):
            for python_type, typ in (
                (bool, BOOL),
                (int, NAT),
                (float, FLOAT),
                (str, STRING),
            ):
                if isinstance(node.value, python_type):
                    return typ
            return None
        if isinstance(node, PyName):
            return types.get(node.id)
        if isinstance(node, PyBinOp):
            return join(self.infer(node.left, types), self.infer(node.right, types))
        if isinstance(node, PyCompare):
            return BOOL
        if isinstance(node, PyUnaryOp):
            return BOOL if node.op == "not" else self.infer(node.operand, types)
        if isinstance(node, PyIfExp):
            return join(self.infer(node.body, types), self.infer(node.orelse, types))
        if isinstance(node, PyBoolOp):
            values = [self.infer(v, types) for v in node.values]
            return BOOL if all(v == BOOL for v in values) else None
        if isinstance(node, PyList):
            elem = None
            for e in node.elts:
                elem = join(elem, self.infer(e, types))
            return list_of(elem)
        if isinstance(node, PySubscript):
            base = self.infer(node.value, types)
            return base if isinstance(node.slice, PySlice) else element_type(base)
        if isinstance(node, PyCall):
            return self._infer_call(node, types)
        return None

    def _infer_call(self, node: PyCall, types: Types) -> LeanExpr | None:
        func = node.func
        if isinstance(func, PyAttribute):
            if func.value == PyName("math"):
                return NAT if func.attr in _INTEGER_MATH else FLOAT
            return None
        if not isinstance(func, PyName):
            return None
        if func.id in self.functions:
            return self.functions[func.id]
        if func.id == "float":
            return FLOAT
        if func.id == "len":
            return NAT
        if func.id in ("abs", "max", "min") and node.args:
            typ = self.infer(node.args[0], types)
            for arg in node.args[1:]:
                typ = join(typ, self.infer(arg, types))
            return typ if len(node.args) > 1 or func.id == "abs" else element_type(typ)
        if func.id == "sum" and node.args:
            return element_type(self.infer(node.args[0], types))
        return None

    def local_types(self, body: list[PyStmt], params: Types) -> Types:
        """Types of the variables assigned in *body*, and of *params*."""
        types = dict(params)
        # A variable may get its type from one that is assigned further down
        while True:
            before = dict(types)
            self._visit(body, types)
            if types == before:
                return types

    def _visit(self, stmts: list[PyStmt], types: Types) -> None:
        for s in stmts:
            target = getattr(s, "target", None)
            typ = None
            if isinstance(s, PyFor):
                if isinstance(s.iter, PyCall) and s.iter.func == PyName("range"):
                    typ = NAT
                else:
                    typ = element_type(self.infer(s.iter, types))
            elif isinstance(s, PyAnnAssign):
                typ = self.annotation(s.annotation)
            elif isinstance(s, PyAssign):
                typ = self.infer(s.value, types)
            elif isinstance(s, PyAugAssign):
                typ = join(self.infer(s.target, types), self.infer(s.value, types))
            if isinstance(target, PyName) and typ is not None:
                joined = join(types.get(target.id), typ)
                if joined is not None:
                    types[target.id] = joined
            for block in ("body", "orelse"):
                nested = getattr(s, block, None)
                if isinstance(nested, list) and not isinstance(s, PyFunctionDef):
                    self._visit(nested, types)
            if isinstance(s, PyMatch):
                for case in s.cases:
                    self._visit(case.body, types)
