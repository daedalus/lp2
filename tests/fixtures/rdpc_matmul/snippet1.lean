def Field (F : Type) :=
  Σ' zero : F,
  Σ' one : F,
  Σ' add : F → F → F,
  Σ' neg : F → F,
  Σ' mul : F → F → F,
  let isUnit := fun x => ∃ y : F, mul y x = one
  Σ' inverse : (x : F) → isUnit x → F,
    ((∀ x y z, add (add x y) z = add x (add y z)) ∧
     (∀ x y, add x y = add y x) ∧
     (∀ x, add zero x = x) ∧
     (∀ x, add (neg x) x = zero) ∧
     (∀ x y z, mul (mul x y) z = mul x (mul y z)) ∧
     (∀ x y, mul x y = mul y x) ∧
     (∀ x, mul one x = x) ∧
     (∀ x y z, mul x (add y z) = add (mul x y) (mul x z))) ∧
    (one ≠ zero) ∧
    (∀ x, ¬ isUnit x → x = zero) ∧
    (∀ (x : F) (h : isUnit x), mul (inverse x h) x = one)
