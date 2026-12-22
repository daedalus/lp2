def CountsWithinExponent (actual expected : OperationCounts)
    (p size multiplier : Nat) : Prop :=
  actual.additions = expected.additions ∧
  actual.multiplications = expected.multiplications ∧
  actual.additions ^ (4 * p) ≤ multiplier * size ^ (9 * p + 1) ∧
  actual.multiplications ^ (4 * p) ≤ multiplier * size ^ (9 * p + 1)

theorem rectangularOperationCountsWithinExponent {F : Type} (field : Field F)
    (p : Nat) (hp : 1 ≤ p) :
  let multiplier := Application.rectangularExponentMultiplier field p hp
  0 < multiplier ∧
    ∀ (m k n : Nat) (hm : 1 ≤ m) (hk : 1 ≤ k) (hn : 1 ≤ n)
      (A : Matrix F m k) (B : Matrix F k n),
      let program := compileRectangular field hm hk hn p hp
      let run := multiplyWithCounts ⟨field⟩ program A B
      CountsWithinExponent run.val.2 (programOperationCounts program)
        p (max m (max k n)) multiplier :=
  Application.rectangularOperationCountsMeetExponent field p hp Matrix.elements

theorem rectangularTotalArithmeticMeetsExponent {F : Type} (field : Field F)
    (p : Nat) (hp : 1 ≤ p) :
    let multiplier := Application.rectangularExponentMultiplier field p hp
    0 < multiplier ∧
      ∀ (m k n : Nat) (hm : 1 ≤ m) (hk : 1 ≤ k) (hn : 1 ≤ n)
        (A : Matrix F m k) (B : Matrix F k n),
        let program := compileRectangular field hm hk hn p hp
        let counts := (multiplyWithCounts ⟨field⟩ program A B).val.2
        (counts.additions + counts.multiplications) ^ (4 * p) ≤
          multiplier * max m (max k n) ^ (9 * p + 1) :=
  Application.rectangularTotalArithmeticWithinComputedBound field p hp Matrix.elements

theorem rectangularTotalMinimumExists {F : Type} (field : Field F)
    (m k n : Nat) (hm : 1 ≤ m) (hk : 1 ≤ k) (hn : 1 ≤ n) :
    ∃ p : Nat, ∃ hp : 1 ≤ p, ∀ (q : Nat) (hq : 1 ≤ q),
      let best := programOperationCounts (compileRectangular field hm hk hn p hp)
      let other := programOperationCounts (compileRectangular field hm hk hn q hq)
      best.additions + best.multiplications ≤ other.additions + other.multiplications :=
  Application.ArrayProducts.rectangularMinimumPrice field m k n hm hk hn
