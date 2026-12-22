structure Matrix (F : Type) (rows columns : Nat) where
  elements : Vector (Vector F columns) rows

instance {F : Type} {rows columns : Nat} :
    GetElem (Matrix F rows columns) (Fin rows × Fin columns) F (fun _ _ => True) where
  getElem matrix index _ :=
    let (row, column) := index
    (matrix.elements.get row).get column

def dot {F : Type} {m k n : Nat} (field : Field F)
    (A : Matrix F m k) (B : Matrix F k n) (i : Fin m) (j : Fin n) : F :=
  let ⟨zero, _, add, _, mul, _, _⟩ := field
  let terms := List.ofFn (fun l : Fin k => mul A[(i, l)] B[(l, j)])
  terms.foldl add zero
