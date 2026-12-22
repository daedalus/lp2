abbrev MatrixMultiplicationProgram {F : Type} (field : Field F) (m k n : Nat) :=
  Application.ArrayProducts.MatrixMultiplicationProgram field m k n

structure OperationCounts where
  additions : Nat
  multiplications : Nat

def programOperationCounts {F : Type} {m k n : Nat} {field : Field F}
    (program : MatrixMultiplicationProgram field m k n) : OperationCounts :=
  let counts := Application.ArrayProducts.programOperationCounts program
  { additions := counts.1, multiplications := counts.2 }

def compileRectangular {F : Type} {m k n : Nat} (field : Field F)
    (hm : 1 ≤ m) (hk : 1 ≤ k) (hn : 1 ≤ n)
    (precision : Nat) (hp : 1 ≤ precision) : MatrixMultiplicationProgram field m k n :=
  Application.compileRectangular field hm hk hn precision hp
