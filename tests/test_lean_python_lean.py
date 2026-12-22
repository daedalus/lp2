"""Lean → Python → Lean gives back the definitions and theorem statements.

The expected texts were checked with Lean 4.15.0: they compile, and mean the
same as the sources.
"""

import pytest

from lp2 import lean_to_py, py_to_lean


def round_trip(src: str) -> str:
    return py_to_lean(lean_to_py(src, strict=True)).strip()


# These come back exactly as they are.
UNCHANGED = {
    "nat_and_int": "def f (n : Nat) (z : Int) : Int :=\n  z + 1",
    "function_type": (
        "def loop (a : Nat → Int) (x0 : Nat) (x1 : List Nat) : List Nat :=\n"
        "  match x0, x1 with\n"
        "  | 0, _ => []\n"
        "  | i + 1, [] => i :: loop a i []\n"
        "  | i + 1, j :: s => if a i < a j then j :: s else loop a i s"
    ).replace(
        "=> if a i < a j then j :: s else loop a i s",
        "=>\n    if a i < a j then\n      j :: s\n    else\n      loop a i s",
    ),
    "option": (
        "def f (n : Nat) (o : Option Nat) : Option Nat :=\n"
        "  match o with\n"
        "  | some m => some (m + n)\n"
        "  | none => none"
    ),
    "product": (
        "def f (t : Nat × Nat × Int) (p : List (Nat × Bool)) : Int :=\n"
        "  match p with\n"
        "  | (_, true) :: _ => t.2.2\n"
        "  | _ => -t.2.2 + 1"
    ),
    "bool_operators": (
        "def f (a : Bool) (b : Bool) (c : Bool) : Bool :=\n  (a || b) && !(b && c) || a"
    ),
    "prop_operators": (
        "def P (a : Nat → Int) (i : Nat) (v : Int) : Prop :=\n"
        "  (∀ j, j ≤ i → a j ≤ v) ∧ (∃ j, j ≤ i ∧ a j = v)"
    ),
    "nested_function": (
        "partial def f (n : Nat) : Nat :=\n"
        "  let rec go (i : Nat) (acc : Nat) : Nat :=\n"
        "    if i > n then\n"
        "      acc\n"
        "    else\n"
        "      go (i + 1) (acc + i)\n"
        "  go 0 0"
    ),
    "methods": (
        "def f (g : Nat → Nat → Nat) (xs : List Nat) : List Nat :=\n"
        "  (xs.map (g 1)).filter (fun x => x > 2)"
    ),
    "beq_only": (
        "def f {α : Type} [BEq α] (x : α) (y : α) : Nat :=\n"
        "  if x == y then\n    1\n  else\n    0"
    ),
    "structure": (
        "structure Lawful {α : Type} (eqv : α → α → Bool) where\n"
        "  symm : ∀ x y, eqv x y = eqv y x"
    ),
    "inductive": (
        "inductive Color where\n  | red\n  | green\n  deriving Repr, BEq\n\n"
        "def f (c : Color) : Color :=\n"
        "  match c with\n  | Color.red => Color.green\n  | _ => c"
    ),
    "namespace": "namespace A.B\n\ndef f (n : Nat) : Nat :=\n  n\n\nend A.B",
    "private": "private def f (n : Nat) : Nat :=\n  n",
}


@pytest.mark.parametrize("src", UNCHANGED.values(), ids=UNCHANGED.keys())
def test_unchanged(src: str) -> None:
    assert round_trip(src) == src


STATEMENTS = {
    "hypotheses": "(a : Nat) (h : a ≠ 0) (h2 : a < 5 ∧ a > 1) : ¬a = 0",
    "iff": "(a : Nat) (b : Nat) : a < b ↔ b > a",
    "binders_after_hypothesis": (
        "(p : Nat → Bool) : ∀ (l : List Nat), l.all p = true → (∀ x, x ∈ l → p x = true)"
    ),
}


@pytest.mark.parametrize("statement", STATEMENTS.values(), ids=STATEMENTS.keys())
def test_theorem_statement(statement: str) -> None:
    theorem = f"theorem t {statement} := by\n  sorry"
    assert round_trip(theorem) == theorem


def test_equations_become_a_match() -> None:
    src = "def f : List Nat → Nat\n  | [] => 0\n  | x :: xs => x + f xs\n"
    assert round_trip(src) == (
        "def f (x0 : List Nat) : Nat :=\n"
        "  match x0 with\n  | [] => 0\n  | x :: xs => x + f xs"
    )


def test_some_is_restored_around_a_quantified_variable() -> None:
    src = (
        "def P (v : Int) : Prop := v > 0\n"
        "def Q (o : Option Int) : Prop := ∃ v, o = some v ∧ P v\n"
    )
    assert "∃ v, o = some v ∧ P v" in round_trip(src)


def test_section_variables_become_parameters() -> None:
    src = (
        "section\nvariable {α : Type} [DecidableEq α]\n"
        "def f (x y : α) : Nat := if x = y then 1 else 0\nend\n"
    )
    out = round_trip(src)
    assert "def f {α : Type} [DecidableEq α] (x : α) (y : α) : Nat :=" in out


class TestEditedPython:
    SRC = "theorem t (n : Nat) (h : n > 2) : n > 1 := by omega\n"

    def test_edits_carry_over(self) -> None:
        python = lean_to_py(self.SRC).replace("n > 2)", "n > 5)")
        assert "theorem t (n : Nat) (h : n > 5) : n > 1" in py_to_lean(
            python.replace("(h : n > 5)", "(h : n > 2)")
        )

    def test_removed_hypothesis_is_an_error(self) -> None:
        python = lean_to_py(self.SRC).replace("(not (n > 2)) or ", "")
        with pytest.raises(ValueError, match="without hypothesis h"):
            py_to_lean(python)

    def test_other_parameters_use_the_annotations(self) -> None:
        python = lean_to_py("def f (n : Nat) : Int := 1\n")
        python = python.replace("def f(n: int)", "def f(n: int, m: bool)")
        assert py_to_lean(python).startswith("def f (n : Nat) (m : Bool) : Nat :=")

    def test_new_function(self) -> None:
        python = lean_to_py("def f (n : Int) : Int := n\n")
        python += "\ndef g(b: bool) -> bool:\n    return b\n"
        out = py_to_lean(python)
        assert "def f (n : Int) : Int" in out
        assert "def g (b : Bool) : Bool" in out


def test_what_python_lost_is_an_error() -> None:
    src = (
        "inductive T where\n  | leaf\n  | node (l : T)\n\n"
        "def f (t : T) : Nat := match t with\n"
        "  | T.leaf => 0\n  | T.node _ => 1\n"
    )
    with pytest.raises(ValueError, match=r"constructor pattern T\.node"):
        py_to_lean(lean_to_py(src))


class TestOrdinaryPython:
    """Python that was not written by lp2."""

    def test_list_patterns(self) -> None:
        out = py_to_lean(
            "def f(xs: list[int]) -> int:\n"
            "    match xs:\n"
            "        case []:\n            return 0\n"
            "        case [x]:\n            return x\n"
            "        case [x, *rest]:\n            return f(rest)\n"
        )
        assert "| [] => 0" in out
        assert "| x :: [] => x" in out
        assert "| x :: rest => f rest" in out

    def test_star_must_be_last(self) -> None:
        with pytest.raises(ValueError, match="before the end"):
            py_to_lean(
                "def f(xs: list[int]) -> int:\n"
                "    match xs:\n        case [*_, x]:\n            return x\n"
            )

    def test_case_condition(self) -> None:
        out = py_to_lean(
            "def f(p: tuple[int, int]) -> int:\n"
            "    match p:\n"
            "        case (0, b):\n            return b\n"
            "        case (a, b) if a > 3:\n            return a\n"
            "        case _:\n            return 7\n"
        )
        # Lean rejects an arm after `(a, b)`: it can never be reached
        assert out.count("| _ => 7") == 1
        assert "| (a, b) => if a > 3 then a else match p with" in out

    def test_condition_on_the_last_case(self) -> None:
        with pytest.raises(ValueError, match="last case"):
            py_to_lean(
                "def f(n: int) -> int:\n"
                "    match n:\n        case m if m > 3:\n            return m\n"
            )

    def test_match_inside_an_arm(self) -> None:
        out = py_to_lean(
            "def f(n: int) -> int:\n"
            "    match n:\n"
            "        case 0:\n"
            "            match n:\n                case _:\n                    return 5\n"
            "        case _:\n            return 9\n"
        )
        assert "| 0 => (match n with" in out

    def test_literal_patterns(self) -> None:
        source = (
            "def f(b: bool) -> str:\n"
            "    match b:\n        case {}:\n            return 'y'\n"
            "        case _:\n            return 'n'\n"
        )
        assert '| true => "y"' in py_to_lean(source.format("True"))
        assert '| "a" => "y"' in py_to_lean(source.format("'a'"))

    def test_nested_functions(self) -> None:
        out = py_to_lean(
            "def f(n: int) -> int:\n"
            "    def go(i: int) -> int:\n"
            "        return 0 if i == 0 else go(i - 1)\n"
            "    def twice(i: int) -> int:\n        return i * 2\n"
            "    return go(twice(n))\n"
        )
        assert "let rec go (i : Nat) : Nat :=" in out
        assert "let twice (i : Nat) : Nat := i * 2" in out

    def test_negation(self) -> None:
        assert ":=\n  -x" in py_to_lean("def f(x: float) -> float:\n    return -x\n")
