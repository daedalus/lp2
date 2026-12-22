"""Regression tests from the Lean snippets of the rdpc.ai article
"Computing Matrix Multiplication With Exponent 9/4"
(https://rdpc.ai/ComputingMatrixMultiplicationWithExponentNineFourths/).

The snippets live in ``tests/fixtures/rdpc_matmul``.  Before these fixes most of
their content was silently dropped by the Lean → Python direction.
"""

import ast
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from lp2 import lean_to_py
from lp2.codegen.lean4_codegen import generate_lean
from lp2.parser.lean_parser import LeanParser

FIXTURES = Path(__file__).parent / "fixtures" / "rdpc_matmul"
SNIPPETS = sorted(FIXTURES.glob("snippet*.lean"))


def _snippet(n: int) -> str:
    return (FIXTURES / f"snippet{n}.lean").read_text()


def _all_snippets() -> str:
    # snippet3 holds the imports, so it goes first
    order = [3, 1, 2, 4, 5, 6, 7, 8]
    return "\n\n".join(_snippet(n) for n in order)


def _run(src: str, **names: object) -> dict:
    """Execute generated Python with the given names predefined."""
    stubs = {"Type": type, "Prop": bool, "Any": object, "Field": dict, "Fin": dict}
    ns: dict = {**stubs, **names}
    exec(compile(src, "<lp2>", "exec"), ns)  # noqa: S102
    return ns


# ---------------------------------------------------------------------------
# Whole snippets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", SNIPPETS, ids=lambda p: p.stem)
def test_snippet_translates_completely(path: Path) -> None:
    src = path.read_text()
    out = lean_to_py(src, strict=True)
    ast.parse(out)
    assert "untranslated" not in out


def test_all_snippets_together_translate_completely() -> None:
    out = lean_to_py(_all_snippets(), strict=True)
    ast.parse(out)
    expected_defs = [
        "Field",
        "dot",
        "MatrixMultiplicationProgram",
        "programOperationCounts",
        "compileRectangular",
        "multiply",
        "CountingField_add",
        "CountingField_mul",
        "multiplyWithCounts",
        "multiplyWithCountsPreservesElements",
        "CountsWithinExponent",
        "rectangularOperationCountsWithinExponent",
        "rectangularTotalArithmeticMeetsExponent",
        "rectangularTotalMinimumExists",
        "compileSquare",
        "squareOperationCountsWithinExponent",
        "squareTotalArithmeticMeetsExponent",
    ]
    for name in expected_defs:
        assert f"def {name}(" in out, name
    for cls in ("Matrix", "OperationCounts", "CountingField", "instGetElemMatrix"):
        assert f"class {cls}" in out, cls


def test_snippet2_dot_product() -> None:
    out = lean_to_py(_snippet(2))
    assert "elements: Any" in out
    assert "(zero, _, add, _, mul, _, _) = field" in out
    # A[(i, l)] is an argument of mul, not an index into `mul A`
    assert "mul(A[(i, l)], B[(l, j)])" in out
    assert "foldl(terms, add, zero)" in out
    assert "(row, column) = index" in out


def test_snippet3_imports() -> None:
    out = lean_to_py(_snippet(3))
    assert (
        "from rdpc.MatrixMultiplicationExponent.Application import ArrayProducts" in out
    )
    assert "from rdpc.MatrixMultiplicationExponent import *" in out


def test_snippet4_namespace_calls_and_struct_instance() -> None:
    out = lean_to_py(_snippet(4))
    assert "Application.compileRectangular(field, hm, hk, hn, precision, hp)" in out
    assert "Application.ArrayProducts.programOperationCounts(program)" in out
    assert "OperationCounts(additions=counts[0], multiplications=counts[1])" in out


def test_snippet5_subtype_proof_is_erased() -> None:
    out = lean_to_py(_snippet(5))
    # Matrix is not declared in this snippet, so `.elements` stays field notation
    assert "programEvalMatrix(field, program, elements(A), elements(B))" in out
    assert "programEvalMatrixIsMultiplication" not in out


def test_snippet6_counting_field() -> None:
    out = lean_to_py(_snippet(6))
    assert "(_, _, add, _, _, _, _) = counting.field" in out
    # `counting.add` as a function value is partially applied
    assert "(lambda x, y: CountingField_add(counting, x, y))" in out
    assert "return (run[0], (run[1][0], run[1][1]))" in out


def test_snippet7_exponent_uses_power() -> None:
    out = lean_to_py(_snippet(7))
    assert "^" not in out
    assert "additions(actual) ** (4 * p) <= multiplier * size ** (9 * p + 1)" in out
    assert "exists_((lambda p: exists_((lambda hp: forall_(" in out


def test_counts_within_exponent_runs() -> None:
    src = _snippet(4) + "\n" + _snippet(7)
    ns = _run(lean_to_py(src))
    counts = ns["OperationCounts"]
    ok = counts(additions=8, multiplications=8)
    # 8^4 = 4096 ≤ 1 * 4^(9+1); 3 ^ 4 would be 7 under XOR, so check exactly
    assert ns["CountsWithinExponent"](ok, ok, 1, 4, 1) is True
    big = counts(additions=10**6, multiplications=8)
    assert ns["CountsWithinExponent"](big, big, 1, 2, 1) is False
    assert ns["CountsWithinExponent"](ok, big, 1, 4, 1) is False


def test_get_elem_instance_runs() -> None:
    ns = _run(
        lean_to_py(_snippet(2)),
        get=lambda xs, i: xs[i],
        elements=lambda m: m.elements,
    )
    m = ns["Matrix"](elements=[[1, 2], [3, 4]])
    assert ns["instGetElemMatrix"].getElem(m, (1, 0), None) == 3


# ---------------------------------------------------------------------------
# Individual constructs
# ---------------------------------------------------------------------------


class TestPower:
    def test_hat_is_power(self) -> None:
        out = lean_to_py("def f (a b : Nat) : Nat := a ^ b\n")
        assert "a ** b" in out

    def test_power_precedence(self) -> None:
        out = lean_to_py("def f (a b : Nat) : Nat := a ^ (b + 1) * 2\n")
        assert "a ** (b + 1) * 2" in out

    def test_left_nested_power_keeps_parens(self) -> None:
        out = lean_to_py("def f (a b c : Nat) : Nat := (a ^ b) ^ c\n")
        assert "(a ** b) ** c" in out
        ns = _run(out)
        assert ns["f"](2, 3, 2) == 64


class TestProjections:
    def test_namespace_call(self) -> None:
        out = lean_to_py("def f (x : Nat) : Nat := Foo.Bar.baz x 1\n")
        assert "Foo.Bar.baz(x, 1)" in out

    def test_local_capitalised_param_is_not_a_namespace(self) -> None:
        out = lean_to_py("def f (A : Nat) : Nat := A.succ\n")
        assert "succ(A)" in out

    def test_field_notation_with_arguments(self) -> None:
        out = lean_to_py("def f (xs : List Nat) : Nat := xs.foldl add 0\n")
        assert "foldl(xs, add, 0)" in out

    def test_tight_projection_binds_to_argument(self) -> None:
        out = lean_to_py("def f (g : Nat) (a b : Nat) : Nat := g a.succ b.succ\n")
        assert "g(succ(a), succ(b))" in out

    def test_numeric_projections(self) -> None:
        out = lean_to_py("def f (p : Nat × (Nat × Nat)) : Nat := p.1 + p.2.1\n")
        assert "p[0] + p[1][0]" in out

    def test_struct_field_is_attribute(self) -> None:
        src = "structure P where\n  x : Nat\n\ndef f (p : P) : Nat := p.x + 1\n"
        out = lean_to_py(src)
        assert "p.x + 1" in out

    def test_index_vs_application(self) -> None:
        out = lean_to_py("def f (g : Nat) (a : Nat) : Nat := g a[0] [1]\n")
        assert "g(a[0], [1])" in out


class TestLet:
    def test_let_without_in(self) -> None:
        src = "def f (x : Nat) : Nat :=\n  let y := x + 1\n  y * 2\n"
        out = lean_to_py(src)
        assert "y = x + 1" in out
        assert _run(out)["f"](3) == 8

    def test_let_with_in_still_works(self) -> None:
        out = lean_to_py("def f (x : Int) : Int := let y := x + 1 in y * 2\n")
        assert _run(out)["f"](3) == 8

    def test_destructuring_let(self) -> None:
        src = "def f (p : Nat × Nat) : Nat :=\n  let ⟨a, b⟩ := p\n  a + b\n"
        out = lean_to_py(src)
        assert "(a, b) = p" in out
        assert _run(out)["f"]((2, 5)) == 7

    def test_let_in_expression_position(self) -> None:
        src = "def f (x : Nat) : Bool :=\n  x > 0 ∧\n    let y := x * 2\n    y > 3\n"
        out = lean_to_py(src)
        ns = _run(out)
        assert ns["f"](2) is True
        assert ns["f"](1) is False


class TestQuantifiers:
    def test_exists(self) -> None:
        out = lean_to_py("theorem t : ∃ n : Nat, n > 0 := ⟨1, rfl⟩\n")
        assert "exists_((lambda n: n > 0))" in out

    def test_nested_forall_in_conjunction(self) -> None:
        out = lean_to_py(
            "theorem t (k : Nat) : k ≥ 0 ∧ ∀ n : Nat, n + k ≥ k := sorry\n"
        )
        assert "k >= 0 and forall_((lambda n: n + k >= k))" in out

    def test_forall_lifted_through_let(self) -> None:
        src = (
            "theorem t (k : Nat) :\n  let m := k + 1\n  ∀ n : Nat, n + m > n := sorry\n"
        )
        out = lean_to_py(src)
        assert "def t(k: int, n: int) -> bool:" in out
        assert _run(out)["t"](1, 5) is True

    def test_implication(self) -> None:
        out = lean_to_py("theorem t (a b : Bool) : a = true → b = true := sorry\n")
        ns = _run(out)
        assert ns["t"](False, False) is True
        assert ns["t"](True, False) is False

    def test_sigma_type(self) -> None:
        out = lean_to_py("def S (F : Type) := Σ' x : F, Σ' y : F, x = y\n")
        assert "return tuple" in out

    def test_membership_still_parses(self) -> None:
        out = lean_to_py("def f (x : Nat) (s : List Nat) : Bool := x ∈ s\n")
        assert "x in s" in out


class TestCommands:
    def test_structure_where_fields(self) -> None:
        src = "structure C where\n  additions : Nat\n  multiplications : Nat\n"
        out = lean_to_py(src)
        assert "additions: int" in out and "multiplications: int" in out
        ns = _run(out, dataclass=dataclass)
        assert ns["C"](additions=1, multiplications=2).multiplications == 2

    def test_anonymous_structure_instance(self) -> None:
        src = (
            "structure C where\n  a : Nat\n  b : Nat\n\n"
            "def mk (x : Nat) : C := { a := x, b := x + 1 }\n"
        )
        out = lean_to_py(src)
        assert "C(a=x, b=x + 1)" in out

    def test_instance_where_with_wildcard_param(self) -> None:
        src = "instance : Foo Nat where\n  foo x _ := x + 1\n  bar := 0\n"
        out = lean_to_py(src)
        assert "class instFooNat" in out
        assert "@staticmethod" in out
        ns = _run(out)
        assert ns["instFooNat"].foo(1, None) == 2

    def test_abbrev(self) -> None:
        out = lean_to_py("abbrev Size := Nat\n\ndef f (x : Nat) : Nat := x\n")
        assert "def Size(" in out and "def f(" in out

    def test_subtype_return_type(self) -> None:
        src = "def f (x : Nat) : {y : Nat // y > x} :=\n  ⟨x + 1, by omega⟩\n"
        out = lean_to_py(src)
        assert "-> int" in out
        assert _run(out)["f"](1) == 2

    def test_subtype_val_is_erased(self) -> None:
        out = lean_to_py("def g (x : Nat) : Nat := (f x).val + 1\n")
        assert "f(x) + 1" in out


class TestUntranslated:
    SRC = (
        "def good1 (x : Nat) : Nat := x\n\n"
        "macro_rules | `(foo) => `(bar)\n\n"
        "def good2 (x : Nat) : Nat := x + 1\n"
    )

    def test_unparsable_command_is_kept_as_comment(self) -> None:
        out = lean_to_py(self.SRC)
        assert "def good1(" in out and "def good2(" in out
        assert "# lp2: untranslated Lean:" in out
        assert "#   macro_rules" in out
        ast.parse(out)

    def test_strict_raises(self) -> None:
        with pytest.raises(SyntaxError, match="line 3"):
            lean_to_py(self.SRC, strict=True)

    def test_failed_definition_does_not_swallow_the_next(self) -> None:
        src = "def bad (x : Nat) : Nat := ) (\n\ndef good (x : Nat) : Nat := x\n"
        out = lean_to_py(src)
        assert "def good(" in out
        assert "#   def bad" in out

    def test_cli_warns(self, tmp_path: Path) -> None:
        p = tmp_path / "t.lean"
        p.write_text(self.SRC)
        r = subprocess.run(
            [sys.executable, "-m", "lp2", "lean2py", str(p)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 0
        assert "line 3" in r.stderr


def test_new_nodes_generate_lean() -> None:
    src = (
        "def f (p : Nat × Nat) (xs : List Nat) : {n : Nat // n > 0} :=\n"
        "  let ⟨a, b⟩ := p\n"
        "  ⟨xs[a] + b, sorry⟩\n\n"
        "theorem t : ∃ n : Nat, n > 0 := sorry\n\n"
        "def S (F : Type) := Σ' x : F, x = x\n"
    )
    out = generate_lean(LeanParser(src).parse_module())
    assert "{n : Nat // n > 0}" in out
    assert "xs[a]" in out
    assert "∃ (n : Nat), n > 0" in out
    assert "Σ' (x : F), x = x" in out
