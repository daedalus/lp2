structure CountingField (F : Type) where
  field : Field F

def CountingField.add {F : Type} (counting : CountingField F) (x y : F) :
    F × (Nat × Nat) :=
  let ⟨_, _, add, _, _, _, _⟩ := counting.field
  (add x y, (1, 0))

def CountingField.mul {F : Type} (counting : CountingField F) (x y : F) :
    F × (Nat × Nat) :=
  let ⟨_, _, _, _, mul, _, _⟩ := counting.field
  (mul x y, (0, 1))

def multiplyWithCounts {F : Type} {m k n : Nat} (counting : CountingField F)
    (program : MatrixMultiplicationProgram counting.field m k n)
    (A : Matrix F m k) (B : Matrix F k n) :
    {run : Matrix F m n × OperationCounts //
      run.2.additions = (programOperationCounts program).additions ∧
      run.2.multiplications = (programOperationCounts program).multiplications} :=
  let run := Application.ArrayProducts.programEvalMatrixWithFieldCalls
    counting.field program counting.add counting.mul A.elements B.elements
  ⟨(⟨run.1⟩, ⟨run.2.1, run.2.2⟩),
    Application.ArrayProducts.programFieldCallCountsExactly
      counting.field program counting.add counting.mul (fun _ _ => rfl) (fun _ _ => rfl)
      A.elements B.elements⟩

theorem multiplyWithCountsPreservesElements {F : Type} {m k n : Nat} (field : Field F)
    (program : MatrixMultiplicationProgram field m k n)
    (A : Matrix F m k) (B : Matrix F k n) :
    let plain := (multiply field program A B).val
    let counted := (multiplyWithCounts ⟨field⟩ program A B).val.1
    ∀ (i : Fin m) (j : Fin n), plain[(i, j)] = counted[(i, j)] :=
  Application.countedMultiplicationPreservesElements field program A.elements B.elements
