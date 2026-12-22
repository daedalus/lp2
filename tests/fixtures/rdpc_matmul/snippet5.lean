def multiply {F : Type} {m k n : Nat} (field : Field F)
    (program : MatrixMultiplicationProgram field m k n)
    (A : Matrix F m k) (B : Matrix F k n) :
    {result : Matrix F m n // ∀ (i : Fin m) (j : Fin n),
      result[(i, j)] = dot field A B i j} :=
  let result : Matrix F m n :=
    ⟨Application.ArrayProducts.programEvalMatrix field program A.elements B.elements⟩
  ⟨result,
    Application.programEvalMatrixIsMultiplication field program A.elements B.elements⟩
