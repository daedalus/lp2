"""Types of loop variables (Python → Lean), and `default` (Lean → Python)."""

import pytest

from lp2 import lean_to_py, py_to_lean


def round_trip(source: str) -> dict:
    ns: dict = {}
    exec(compile(lean_to_py(py_to_lean(source)), "<lp2>", "exec"), ns)
    return ns


def loop(init: str, body: str, *, result: str = "float") -> str:
    return py_to_lean(
        f"def f(xs: list[float], n: int) -> {result}:\n"
        f"    t = {init}\n    for x in xs:\n        {body}\n    return t\n"
    )


class TestLoopTypes:
    def test_while_total(self):
        lean = py_to_lean(
            "def total(xs: list[float], n: int) -> float:\n"
            "    t = 0.0\n    i = 0\n    while i < n:\n"
            "        t = t + xs[i]\n        i = i + 1\n    return t\n"
        )
        assert "while_loop (i : Nat) (t : Float) : Float" in lean

    def test_range_total(self):
        lean = py_to_lean(
            "def f(n: int) -> float:\n    t = 0.0\n"
            "    for i in range(n):\n        t += 0.5\n    return t\n"
        )
        assert "loop (i : Nat) (t : Float) : Float" in lean

    def test_list_total(self):
        lean = loop("0.0", "t += x")
        assert "(__xs_tail : List Float) (t : Float) : Float" in lean

    def test_integer_start_of_a_float_total(self):
        assert "let t : Float := 0;" in loop("0", "t += x")

    def test_integers_stay_nat(self):
        lean = loop("0", "t += 1", result="int")
        assert "(t : Nat) : Nat" in lean
        assert "let t := 0;" in lean

    def test_list_accumulator(self):
        lean = loop("[]", "t = t + [x]", result="list[float]")
        assert "let t : List Float := List.nil" in lean
        assert "(t : List Float) : List Float" in lean
        assert "{α : Type} : Add (List α)" in lean

    def test_nat_is_converted_in_float_arithmetic(self):
        lean = py_to_lean(
            "def f(t: float, n: int, xs: list[float]) -> float:\n"
            "    return t / n + t / len(xs) + t * 2\n"
        )
        assert "t / n.toFloat" in lean
        assert "t / (List.length xs).toFloat" in lean
        assert "t * 2" in lean


class TestNestedLoops:
    @pytest.mark.parametrize(
        "body",
        [
            "    for x in xs:\n        for y in xs:\n            t += x * y\n",
            "    for i in range(2):\n        for j in range(2):\n"
            "            t += xs[i] * xs[j]\n",
            "    i = 0\n    while i < 2:\n        j = 0\n        while j < 2:\n"
            "            t = t + xs[i] * xs[j]\n            j = j + 1\n"
            "        i = i + 1\n",
        ],
    )
    def test_nested(self, body):
        source = f"def f(xs: list[float]) -> float:\n    t = 0.0\n{body}    return t\n"
        assert "loop_2" in py_to_lean(source)
        assert round_trip(source)["f"]([1.5, 2.0]) == 12.25

    def test_consecutive(self):
        source = (
            "def f(xs: list[float]) -> float:\n    a = 0.0\n    for x in xs:\n"
            "        a += x\n    b = 0.0\n    for x in xs:\n        b += x * x\n"
            "    return a + b\n"
        )
        assert round_trip(source)["f"]([1.0, 2.0]) == 8.0


class TestDefault:
    GET = "def f(xs: list[float], i: int) -> float:\n    return xs[i]\n"

    def test_out_of_range(self):
        f = round_trip(self.GET)["f"]
        assert f([1.5, 2.5], 1) == 2.5
        with pytest.raises(IndexError):
            f([1.5, 2.5], 2)

    def test_returns_to_lean(self):
        lean = py_to_lean(lean_to_py(py_to_lean(self.GET)))
        assert "| [] => default" in lean
        assert "lp2_default" not in lean

    def test_parameter_named_default(self):
        ns: dict = {}
        exec(lean_to_py("def f (default : Nat) : Nat := default + 1\n"), ns)
        assert ns["f"](1) == 2
