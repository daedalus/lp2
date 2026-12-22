"""Lean → Python output must run, and compute what the Lean source does.

Each test executes the generated module as it is, with nothing predefined.
Expected values are worked out by hand from the Lean semantics.
"""

import sys
import types
from collections.abc import Iterator

import pytest

from lp2 import lean_to_py

MODULE = "lp2_generated"


@pytest.fixture(autouse=True)
def _forget_module() -> Iterator[None]:
    yield
    sys.modules.pop(MODULE, None)


def run(src: str) -> types.ModuleType:
    module = types.ModuleType(MODULE)
    sys.modules[MODULE] = module  # dataclasses look their module up
    code = compile(lean_to_py(src, strict=True), MODULE, "exec")
    exec(code, module.__dict__)  # noqa: S102
    return module


class TestEquations:
    def test_list_recursion(self) -> None:
        m = run(
            "def cnt (v : Int) : List Int → Nat\n"
            "  | [] => 0\n"
            "  | x :: xs => if x = v then cnt v xs + 1 else cnt v xs\n"
        )
        assert m.cnt(1, [1, 2, 1]) == 2

    def test_several_columns_and_successor(self) -> None:
        m = run(
            "def pick : Nat → List Nat → Nat\n"
            "  | _, [] => 0\n"
            "  | 0, x :: _ => x\n"
            "  | n + 1, _ :: xs => pick n xs\n"
        )
        assert [m.pick(i, [7, 8, 9]) for i in range(4)] == [7, 8, 9, 0]

    def test_option_patterns(self) -> None:
        m = run(
            "def step : Option Int × Nat → Int → Option Int × Nat\n"
            "  | (none, _), x => (some x, 1)\n"
            "  | (some c, k), x => if x = c then (some c, k + 1) else (some c, k - 1)\n"
        )
        assert m.step((None, 0), 7) == (7, 1)
        assert m.step((0, 2), 0) == (0, 3)
        assert m.step((7, 2), 3) == (7, 1)

    def test_failed_guard_does_not_overwrite_an_outer_name(self) -> None:
        m = run(
            "def orElse (x : Nat) : Option Nat → Nat\n"
            "  | some x => x + 100\n"
            "  | none => x\n"
        )
        assert m.orElse(5, None) == 5
        assert m.orElse(5, 1) == 101

    def test_match_inside_an_expression(self) -> None:
        m = run(
            "def f (o : Option Nat) (n : Nat) : Nat :=\n"
            "  1 + (match o, n with\n"
            "    | some x, k + 2 => x * k\n"
            "    | none, _ => 10\n"
            "    | _, _ => 20)\n"
        )
        assert (m.f(3, 6), m.f(None, 0), m.f(3, 1)) == (13, 11, 21)

    def test_none_as_pattern_and_value(self) -> None:
        m = run(
            "def before : Option Nat → Option Nat\n"
            "  | none => none\n"
            "  | some n => if n = 0 then none else some (n - 1)\n"
        )
        assert (m.before(None), m.before(0), m.before(3)) == (None, None, 2)

    def test_let_rec(self) -> None:
        m = run(
            "def total (xs : List Nat) : Nat :=\n"
            "  let rec go : List Nat → Nat → Nat\n"
            "    | [], acc => acc\n"
            "    | y :: ys, acc => go ys (acc + y)\n"
            "  go xs 0\n"
        )
        assert m.total([1, 2, 3]) == 6

    def test_nested_match_keeps_the_outer_arms(self) -> None:
        m = run(
            "def f (a b : Nat) : Nat :=\n"
            "  match a with\n"
            "  | 0 =>\n"
            "    match b with\n"
            "    | 0 => 1\n"
            "    | _ => 2\n"
            "  | _ => 3\n"
        )
        assert (m.f(0, 0), m.f(0, 5), m.f(5, 0)) == (1, 2, 3)


class TestSectionVariables:
    SRC = (
        "section\n"
        "variable {α : Type} (p : α → Bool) (unused : Nat)\n\n"
        "def keep : List α → List α\n"
        "  | [] => []\n"
        "  | x :: xs => if p x then x :: keep xs else keep xs\n\n"
        "end\n\n"
        "def positives (xs : List Int) : List Int := keep (fun x => x > 0) xs\n"
    )

    def test_become_leading_parameters(self) -> None:
        m = run(self.SRC)
        assert m.keep(lambda x: x > 1, [1, 2, 3]) == [2, 3]
        assert m.positives([1, -1, 2]) == [1, 2]


class TestOperators:
    @pytest.mark.parametrize(
        ("expr", "expected"),
        [
            ("2 ^ 3 ^ 2", 512),
            ("-2 ^ 2", -4),
            ("(-2) ^ 2", 4),
            ("5 ^^^ 3", 6),
            ("1 + 1 <<< 3", 9),
            ("7 &&& 2 + 1", 3),
            ("10 - (3 - 2)", 9),
            ("2 * (3 + 4) % 5", 4),
        ],
    )
    def test_arithmetic(self, expr: str, expected: int) -> None:
        assert run(f"def f : Int := {expr}\n").f() == expected

    @pytest.mark.parametrize(
        ("expr", "expected"),
        [
            ("(a == b) == c", True),
            ("!(a && b)", True),
            ("!a && b", True),
            ("(a || b) && c", False),
            ("¬ a = b", True),
            ("a = true ↔ b = true ∨ c = true", False),
            ("(if b then a else b) == a", True),
        ],
    )
    def test_boolean(self, expr: str, expected: bool) -> None:
        # Python would chain `a == b == c`, and `not` binds looser than `==`
        m = run(f"def f (a b c : Bool) : Bool := {expr}\n")
        assert m.f(False, True, False) is expected

    def test_pipes_bind_loosest(self) -> None:
        m = run(
            "def neg (b : Bool) : Bool := !b\n\n"
            "def f (a b : Bool) : Bool := neg <| a || b\n\n"
            "def g (a b : Bool) : Bool := a || b |> neg\n"
        )
        assert m.f(False, True) is False
        assert m.g(True, False) is False


class TestApplication:
    def test_constants_are_called(self) -> None:
        m = run(
            "namespace N\n\n"
            "def K : List Nat := [3, 4]\n\n"
            "def f (i : Nat) : Nat := K.getD i 9 + K.length + N.K.length\n\n"
            "end N\n"
        )
        assert (m.f(1), m.f(5)) == (8, 13)

    def test_partial_and_extra_arguments(self) -> None:
        m = run(
            "def add (a b : Nat) : Nat := a + b\n\n"
            "def adder (a : Nat) : Nat → Nat := fun b => a + b\n\n"
            "def f (xs : List Nat) : List Nat := xs.map (add 1)\n\n"
            "def g (a b : Nat) : Nat := adder a b\n"
        )
        assert m.f([1, 2]) == [2, 3]
        assert m.g(1, 2) == 3

    def test_library_functions(self) -> None:
        m = run(
            "def f (n : Nat) : Nat :=\n"
            "  (List.range n).map (· * 2) |>.foldl (fun acc x => acc + x) 0\n\n"
            "def g (xs ys : List Nat) : List Nat := List.zipWith (· + ·) xs ys\n\n"
            "def h (xs : List Nat) (i : Nat) : Option Nat := xs[i]?\n"
        )
        assert m.f(4) == 12
        assert m.g([1, 2], [3, 4]) == [4, 6]
        assert (m.h([5], 0), m.h([5], 1)) == (5, None)

    def test_names_that_shadow_library_functions(self) -> None:
        m = run(
            "def f (xs : List Nat) : Nat :=\n"
            "  let sum := xs.sum\n"
            "  let len := xs.length\n"
            "  sum * len\n\n"
            "def map (xs : List Nat) : List Nat := xs.map (fun x => x + 1)\n"
        )
        assert m.f([1, 2, 3]) == 18
        assert m.map([1]) == [2]

    def test_unicode_names_stay_distinct(self) -> None:
        m = run("def f (α β x₁ x₂ : Nat) : Nat := α + 10 * β + 100 * x₁ + 1000 * x₂\n")
        assert m.f(1, 2, 3, 4) == 4321


class TestTheorems:
    def test_implication_and_lifted_binders(self) -> None:
        m = run(
            "theorem t (n : Nat) : n > 3 → ∀ m : Nat, m > n → m > 4 := by\n"
            "  intro h m hm\n"
            "  omega\n"
        )
        assert m.t(4, 5) is True
        assert m.t(0, 9) is True

    def test_named_hypothesis_restricts_the_statement(self) -> None:
        m = run(
            "def Small (n : Nat) : Prop := n < 3\n\n"
            "theorem t (x y : Nat) (h : x < y) (hs : Small y) : x < 2 := by omega\n"
        )
        assert m.t(1, 2, None, None) is True
        assert m.t(5, 2, None, None) is True  # the hypothesis fails
        assert m.t(5, 9, None, None) is True

    def test_equation_proof_is_skipped(self) -> None:
        m = run(
            "theorem len (xs : List Nat) : xs.length = xs.length\n"
            "  | [] => rfl\n"
            "  | _ :: _ => rfl\n\n"
            "def after : Nat := 1\n"
        )
        assert m.len([1]) is True
        assert m.after() == 1

    def test_proof_left_of_the_keyword(self) -> None:
        m = run(
            "private theorem t (a : Bool) : (a || true) = true := by\n"
            "  cases a <;> rfl\n\n"
            "def after : Nat := 1\n"
        )
        assert m.t(False) is True
        assert m.after() == 1

    def test_bounded_quantifiers_are_decided(self) -> None:
        m = run(
            "def isMax (a : Nat → Int) (i : Nat) (v : Int) : Prop :=\n"
            "  (∀ j, j ≤ i → a j ≤ v) ∧ ∃ j, j ≤ i ∧ a j = v\n\n"
            "def pos (xs : List Int) : Prop := ∀ x ∈ xs, x > 0\n"
        )
        data = [3, 1, 5]
        assert m.isMax(data.__getitem__, 1, 3) is True
        assert m.isMax(data.__getitem__, 2, 3) is False
        assert m.isMax(data.__getitem__, 1, 4) is False
        assert m.pos([1, 2]) is True
        assert m.pos([1, -2]) is False


class TestUntranslatableCodeRaises:
    """A wrong answer is worse than none: these must not return a value."""

    @pytest.mark.parametrize(
        "src",
        [
            "def f (n : Nat) : Prop := ∀ m : Nat, m + n > n\n",
            "def f (n : Int) : Prop := ∀ m : Int, m < n → m < n + 1\n",
            "def f (x : Option Nat) : Option Nat := x.map (fun y => y + 1)\n",
            "def k {n : Nat} (x : Nat) : Nat := n + x\n\ndef f (x : Nat) : Nat := k x\n",
        ],
    )
    def test_raises(self, src: str) -> None:
        m = run(src)
        with pytest.raises(NotImplementedError):
            m.f(3)

    def test_truncated_definition_is_reported(self) -> None:
        with pytest.raises(SyntaxError):
            lean_to_py("def f (x : Nat) : Nat := x + 1 )\n", strict=True)


def test_output_is_self_contained() -> None:
    out = lean_to_py("def f (x : Nat) : Nat := x + 1\n")
    assert "builtins" not in out  # nothing is added that is not needed
