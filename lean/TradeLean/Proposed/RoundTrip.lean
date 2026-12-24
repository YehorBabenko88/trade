import TradeLean.Accounting
/-!
Proposed lemma (accepted example): a flat → long → flat round trip realizes exactly
`q · (exit − entry)` (in money units, i.e. × `moneyScale`), leaves no position, and
cash = initial + realized − fees.
Status: PROVED by `lake build` and `scripts/check_axioms.lean`.
-/
namespace TradeLean.Proposed.RoundTrip
open TradeLean.Accounting

theorem long_round_trip (cash : Int) (q : Nat) (hq : 0 < q) (a b fa fb : Int) :
    let L := run (Ledger.init cash)
      [{ side := .buy, qty := q, price := a, feeBps := fa },
       { side := .sell, qty := q, price := b, feeBps := fb }]
    L.pos = 0 ∧ L.realized = q * (b - a) * moneyScale ∧
      L.cash = cash + L.realized - L.fees := by
  intro L
  have hq0 : q ≠ 0 := by omega
  let f1 : Fill := { side := .buy, qty := q, price := a, feeBps := fa }
  let f2 : Fill := { side := .sell, qty := q, price := b, feeBps := fb }
  let L1 := (step (Ledger.init cash) f1).1
  have h1 : L1 = applyQty (Ledger.init cash) .buy q (a * moneyScale) (feeOf a q fa) := rfl
  have hinv1 : Inv cash L1 := step_inv cash _ f1 (init_inv cash)
  have hlots1 : L1.lots = [⟨q, a * moneyScale⟩] := by
    rw [h1]; simp [applyQty, applyD, Ledger.init, Ledger.pos, lotsQty, Side.sign, hq0]
  have hpos1 : L1.pos = q := by simp [Ledger.pos, hlots1, lotsQty]
  have hreal1 : L1.realized = 0 := by
    rw [h1]; simp [applyQty, applyD, Ledger.init, Ledger.pos, lotsQty, Side.sign]
  have hL : L = applyQty L1 .sell L1.pos.natAbs (b * moneyScale) (feeOf b q fb) := by
    rw [hpos1]; rfl
  have hopp : L1.pos * Side.sell.sign < 0 := by rw [hpos1]; simp [Side.sign]; omega
  obtain ⟨hp, hl, hr⟩ := full_close cash L1 .sell (b * moneyScale) (feeOf b q fb) hinv1 hopp
  have hinv : Inv cash L := by
    rw [hL]; exact applyQty_inv cash L1 _ _ _ _ hinv1
  refine ⟨by rw [hL]; exact hp, ?_, ?_⟩
  · rw [hL, hr, hreal1, hlots1]
    simp only [lotPnls, unrealized]
    grind
  · have := hinv.2
    rw [hL] at this ⊢
    rw [hl] at this
    simp only [basis] at this
    omega

end TradeLean.Proposed.RoundTrip
