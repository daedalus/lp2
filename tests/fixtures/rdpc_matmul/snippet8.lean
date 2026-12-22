def compileSquare {F : Type} (field : Field F)
    (precision : Nat) (hk : 1 ≤ precision) (n : Nat) (hn : 1 ≤ n) :
    MatrixMultiplicationProgram field n n n :=
  compileRectangular field hn hn hn precision hk

theorem squareOperationCountsWithinExponent {F : Type} (field : Field F)
    (p : Nat) (hp : 1 ≤ p) :
  let multiplier := Application.squareExponentMultiplier field p hp
  0 < multiplier ∧
    ∀ (n : Nat) (hn : 1 ≤ n) (A B : Matrix F n n),
      let program := compileSquare field p hp n hn
      let run := multiplyWithCounts ⟨field⟩ program A B
      CountsWithinExponent run.val.2 (programOperationCounts program) p n multiplier :=
  Application.squareOperationCountsMeetExponent field p hp Matrix.elements

theorem squareTotalArithmeticMeetsExponent {F : Type} (field : Field F)
    (p : Nat) (hp : 1 ≤ p) :
    let multiplier := Application.squareExponentMultiplier field p hp
    0 < multiplier ∧
      ∀ (n : Nat) (hn : 1 ≤ n) (A B : Matrix F n n),
        let program := compileSquare field p hp n hn
        let counts := (multiplyWithCounts ⟨field⟩ program A B).val.2
        (counts.additions + counts.multiplications) ^ (4 * p) ≤
          multiplier * n ^ (9 * p + 1) :=
  Application.squareTotalArithmeticWithinComputedBound field p hp Matrix.elements
