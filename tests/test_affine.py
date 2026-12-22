"""Regressions found by transpiling the affine maps in
https://liorpachter.wordpress.com/2026/12/21/affine-transformations/
"""

import sys

import pytest

from lp2 import lean_to_py, py_to_lean
from lp2.cli import main


def run_lean(source: str) -> dict:
    """Transpile Lean to Python and return the namespace it defines."""
    ns: dict = {}
    exec(compile(lean_to_py(source), "<lp2>", "exec"), ns)
    return ns


# ---------------------------------------------------------------------------
# `/` is `//` only on integers
# ---------------------------------------------------------------------------


class TestAffineMaps:
    LEAN = """
def slope (x1 x2 y1 y2 : Float) : Float := (y2 - y1) / (x2 - x1)

def intercept (x1 x2 y1 y2 : Float) : Float := y1 - slope x1 x2 y1 y2 * x1

def giantin (x : Float) : Float := 0.9 + x / 2500

def mito_to_perceval (x : Float) : Float := (x + 0.000001) * 8 / 3 - 0.000001

theorem affine_inv (a b x : Rat) (h : a ≠ 0) : (a * x + b - b) / a = x := by field_simp
"""

    # Numbers quoted in the post
    PAIRS = ((257.451219, 1.00298049), (320.313416, 1.02812537))

    def test_fitted_transformation(self):
        ns = run_lean(self.LEAN)
        (x1, y1), (x2, y2) = self.PAIRS
        assert ns["slope"](x1, x2, y1, y2) == pytest.approx(1 / 2500, abs=1e-10)
        assert ns["intercept"](x1, x2, y1, y2) == pytest.approx(0.9, abs=1e-8)

    def test_transformation_values(self):
        ns = run_lean(self.LEAN)
        assert ns["giantin"](298.269113) == pytest.approx(1.01930765, abs=1e-8)
        assert ns["giantin"](590.457184) == pytest.approx(1.13618287, abs=1e-8)
        assert ns["mito_to_perceval"](0.76827022) == pytest.approx(2.04872225, abs=1e-8)

    def test_rat_theorem(self):
        assert run_lean(self.LEAN)["affine_inv"](2.0, 1.0, 0.5, None) is True


class TestDivisionTypes:
    @pytest.mark.parametrize(
        "source",
        [
            "def f (x : Nat) : Nat := x / 2",
            "def f (x : Int) : Int := x / 2 + 1",
            "def f (x : ℤ) : Bool := x / 2 = 1",
            "def f (n : Fin 5) : Nat := n / 2",
            "def f := 7 / 2",
            # the scrutinee and the exponent have types of their own
            "def f (n : Nat) : Float := match n / 2 with\n  | 0 => 1.0\n  | _ => 2.0",
            "def f (x : Float) : Float := x ^ (1 / 2)",
            "def f (xs : List Nat) : Nat := match xs with\n  | h :: t => h / 2\n  | [] => 0",
            "def g (n : Nat) : Nat := n\ndef f (n : Nat) : Nat := g n / 2",
        ],
    )
    def test_integer(self, source):
        assert " // " in lean_to_py(source + "\n")

    @pytest.mark.parametrize(
        "source",
        [
            "def f (x : Float) : Float := x / 2",
            "def f (x : ℝ) : Bool := x / 2 = 1",
            "def f {K : Type} [Field K] (x : K) : K := x / 2",
            "def f : Float := 1 / 2",
            "def f := 0.5 / 2",
            # one operand's type is shared by the whole expression
            "def f (x : Float) (n : Nat) : Float := x + n / 2",
            "def f (n : Nat) := (n : Float) / 2",
            "def f (n : Nat) := n.toFloat / 2",
            "def f (x : Float) := let y := x; y / 2",
            "def f (x : Float) : Bool := 1 / 2 < x",
            "def f (xs : List Float) : Float := match xs with\n  | h :: t => h / 2\n  | [] => 0",
            "def f (n : Nat) := g n / 2\ndef g (n : Nat) : Float := 1.5",
            "section\nvariable (x : ℝ)\ndef f := x / 2\nend",
            "def g (x : Float) : Float := x\ndef f := g (1 / 2)",
        ],
    )
    def test_not_integer(self, source):
        result = lean_to_py(source + "\n")
        assert " / " in result
        assert "//" not in result

    def test_mixed_in_one_function(self):
        result = lean_to_py(
            "def f (n : Nat) (x : Float) : Bool := n / 2 = 1 && x / 2 = 1"
        )
        assert "n // 2" in result
        assert "x / 2" in result


# ---------------------------------------------------------------------------
# List patterns
# ---------------------------------------------------------------------------


class TestListPatterns:
    @pytest.mark.parametrize(
        ("cons", "nil"), [("h :: t", "[]"), ("List.cons h t", "List.nil")]
    )
    def test_sum(self, cons, nil):
        ns = run_lean(
            f"def total (xs : List Nat) : Nat := match xs with\n"
            f"  | {cons} => h + total t\n  | {nil} => 0\n"
        )
        assert ns["total"]([1, 2, 3]) == 6
        assert ns["total"]([]) == 0

    def test_nested_and_closed(self):
        ns = run_lean(
            "def pairs (xs : List Nat) : List Nat := match xs with\n"
            "  | [] => []\n  | [a] => [a]\n  | a :: b :: t => (a + b) :: pairs t\n"
        )
        assert ns["pairs"]([1, 2, 3, 4, 5]) == [3, 7, 5]

    def test_boolean_body_is_not_truncated(self):
        ns = run_lean(
            "def elem (x : Nat) (xs : List Nat) : Bool := match xs with\n"
            "  | [] => false\n  | h :: t => h == x || elem x t\n"
        )
        assert ns["elem"](3, [1, 2, 3]) is True
        assert ns["elem"](4, [1, 2, 3]) is False

    def test_as_subexpression(self):
        ns = run_lean(
            "def f (xs : List Nat) : Nat := 1 + (match xs with\n"
            "  | [] => 0\n  | [a, 7] => a\n  | h :: t => h * 10)\n"
        )
        assert [ns["f"](xs) for xs in ([], [5, 7], [5, 8], [2])] == [1, 6, 51, 21]

    def test_both_bool_arms(self):
        ns = run_lean(
            "def f (b : Bool) : Nat := match b with\n  | true => 1\n  | false => 0\n"
        )
        assert (ns["f"](True), ns["f"](False)) == (1, 0)

    def test_cli_reports_dropped_definition(self, tmp_path, monkeypatch, capsys):
        path = tmp_path / "bad.lean"
        path.write_text("def ok (x : Nat) : Nat := x\ndef bad := let x 5\n")
        monkeypatch.setattr(sys, "argv", ["lp2", "lean2py", str(path)])
        assert main() == 0
        captured = capsys.readouterr()
        assert "def ok" in captured.out
        assert "skipped a definition at line 2" in captured.err


# ---------------------------------------------------------------------------
# A definition ends where the next command begins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "following",
    [
        "partial def b (x : Int) : Int := x",
        "noncomputable def b (x : Int) : Int := x",
        "@[simp] def b (x : Int) : Int := x",
    ],
)
def test_definition_does_not_absorb_next_modifier(following):
    ns = run_lean(f"def a (x : Int) : Int := x + 1\n\n{following}\n")
    assert ns["a"](1) == 2
    assert ns["b"](1) == 1


def test_definition_does_not_absorb_end():
    ns = run_lean("namespace A\ndef a (x : Int) : Int := x + 1\nend A\n")
    assert ns["a"](1) == 2


# ---------------------------------------------------------------------------
# Python → Lean: element types and Bool conditions
# ---------------------------------------------------------------------------


class TestPyToLean:
    COUNT = """
def close(eps: float, x: float, y: float) -> bool:
    return x - y < eps and y - x < eps


def count_matches(xs: list[float], ys: list[float], n: int, eps: float) -> int:
    i = 0
    hits = 0
    while i < n:
        if close(eps, 0.9 + xs[i] / 2500, ys[i]):
            hits = hits + 1
        i = i + 1
    return hits
"""

    def test_helpers_are_generic(self):
        lean = py_to_lean(
            "def f(xs: list[float], i: int) -> list[float]:\n"
            "    xs[i] = xs[0]\n    return xs\n"
        )
        assert "get {α : Type} [Inhabited α] (xs : List α) (i : Nat) : α" in lean
        assert "set {α : Type} (xs : List α) (i : Nat) (x : α) : List α" in lean

    def test_bool_condition_is_not_compared_to_zero(self):
        assert "≠ 0" not in py_to_lean(self.COUNT)
        assert "if b then" in py_to_lean(
            "def f(b: bool) -> int:\n    return 1 if b else 0\n"
        )

    def test_number_condition_still_is(self):
        assert "if x ≠ 0 then" in py_to_lean(
            "def f(x: int) -> int:\n    return 1 if x else 0\n"
        )
        # `x` is rebound to a number, so its truth value needs the comparison
        assert "≠ 0" in py_to_lean(
            "def f(x: bool) -> int:\n    x = 5\n    if x:\n        return 1\n    return 0\n"
        )

    def test_round_trip_runs(self):
        ns = run_lean(py_to_lean(self.COUNT))
        xs = [257.451219, 320.313416, 298.269113]
        ys = [1.00298049, 1.02812537, 1.5]
        assert ns["count_matches"](xs, ys, 3, 2e-8) == 2
