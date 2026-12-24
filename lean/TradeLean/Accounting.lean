/-!
# Position, cash and realized-PnL accounting of simulated fills

A model of the accounting that `grid/grid/paper_engine.py` performs for
Terminan's paper orders, in exact integer units.

Units (match the Decimal accounting in Grid):
* `qty`   — integer quantity units (Python `Decimal(qty)`);
* `price` — integer price units (Python `Decimal(price)`);
* money   — `1 / moneyScale` of (price × qty). With `moneyScale = 10000` a fee
  rate given in basis points is exact: `fee = price · qty · bps` money units,
  i.e. Python `price · qty · (bps / 10000)`.

Mirrored rules of `paper_engine.match` / `round_trips`:
* a reduce-only fill is cancelled (`REDUCE_ONLY_NO_POSITION`) unless it
  closes the current position, and its quantity is clamped to `|position|`;
* fills fill whole (no partial fills); a fill pays its own fee;
* a flip (closing more than the position) closes it and opens the rest on the
  other side at the same price.

Realized PnL is computed on FIFO lots, which is exact in integers. Python uses
average cost (`avg = (avg·|q| + p·q) / total`), which divides. Both agree on
every completed round trip and on realized + unrealized PnL; see
`docs/FORMAL-VERIFICATION.md` for the link and the Decimal rounding caveat.
-/
namespace TradeLean.Accounting

/-- Money units per (price unit × qty unit). -/
def moneyScale : Int := 10000

inductive Side where
  | buy
  | sell
  deriving Repr, DecidableEq, Inhabited

def Side.sign : Side → Int
  | .buy => 1
  | .sell => -1

def Side.opposite : Side → Side
  | .buy => .sell
  | .sell => .buy

/-- One fill request (Terminan market order filled on one stored trade). -/
structure Fill where
  side : Side
  qty : Nat
  price : Int
  feeBps : Int
  reduceOnly : Bool := false
  deriving Repr, Inhabited

/-- An open FIFO lot: signed quantity and its entry price in money per qty unit. -/
structure Lot where
  qty : Int
  price : Int
  deriving Repr, DecidableEq, Inhabited

def lotsQty : List Lot → Int
  | [] => 0
  | l :: ls => l.qty + lotsQty ls

/-- Signed cost basis `Σ qty · price` (money). -/
def basis : List Lot → Int
  | [] => 0
  | l :: ls => l.qty * l.price + basis ls

/-- Unrealized PnL of the lots at mark `mark` (money per qty unit). -/
def unrealized (mark : Int) : List Lot → Int
  | [] => 0
  | l :: ls => l.qty * (mark - l.price) + unrealized mark ls

/-- Sum of per-lot PnLs when every lot is closed at `p`. -/
def lotPnls (p : Int) (ls : List Lot) : Int := unrealized p ls

theorem lotsQty_append (a b : List Lot) : lotsQty (a ++ b) = lotsQty a + lotsQty b := by
  induction a with
  | nil => simp [lotsQty]
  | cons l ls ih => simp only [List.cons_append, lotsQty, ih]; omega

theorem basis_append (a b : List Lot) : basis (a ++ b) = basis a + basis b := by
  induction a with
  | nil => simp [basis]
  | cons l ls ih => simp only [List.cons_append, basis, ih]; omega

theorem unrealized_eq (mark : Int) (ls : List Lot) :
    unrealized mark ls = mark * lotsQty ls - basis ls := by
  induction ls with
  | nil => simp [unrealized, lotsQty, basis]
  | cons l ls ih => simp only [unrealized, lotsQty, basis, ih]; grind

/-- Close `q` units against FIFO lots of direction `s` (`1` long, `-1` short) at
price `p`. Returns (remaining lots, realized PnL, units left unclosed). -/
def consume (s p : Int) (q : Nat) : List Lot → List Lot × Int × Nat
  | [] => ([], 0, q)
  | l :: ls =>
    if (q : Int) < s * l.qty then
      ({ l with qty := l.qty - s * q } :: ls, (p - l.price) * (s * q), 0)
    else
      let r := consume s p (q - (s * l.qty).toNat) ls
      (r.1, (p - l.price) * l.qty + r.2.1, r.2.2)

/-- All lots point in direction `s`. -/
def Directed (s : Int) (ls : List Lot) : Prop := ∀ l ∈ ls, 0 < s * l.qty

/-- Lots are all long or all short. -/
def Uniform (ls : List Lot) : Prop := Directed 1 ls ∨ Directed (-1) ls

theorem consume_spec (s p : Int) (hs : s = 1 ∨ s = -1) :
    ∀ (ls : List Lot) (q : Nat), Directed s ls →
      let r := consume s p q ls
      lotsQty ls - lotsQty r.1 = s * ((q : Int) - r.2.2) ∧
      r.2.1 = p * (lotsQty ls - lotsQty r.1) - (basis ls - basis r.1) ∧
      Directed s r.1 ∧
      (0 < r.2.2 → r.1 = []) ∧
      r.2.2 ≤ q := by
  intro ls
  induction ls with
  | nil =>
    intro q _
    simp [consume, lotsQty, basis, Directed]
  | cons l ls ih =>
    intro q hd
    have hl : 0 < s * l.qty := hd l (by simp)
    have hrest : Directed s ls := fun x hx => hd x (by simp [hx])
    by_cases hq : (q : Int) < s * l.qty
    · simp only [consume, hq, if_true, lotsQty, basis]
      refine ⟨?_, ?_, ?_, ?_, ?_⟩
      · rcases hs with rfl | rfl <;> omega
      · grind
      · intro x hx
        simp at hx
        rcases hx with rfl | hx
        · rcases hs with rfl | rfl <;> simp <;> omega
        · exact hrest x hx
      · intro h; omega
      · omega
    · simp only [consume, hq, if_false, lotsQty, basis]
      obtain ⟨h1, h2, h3, h4, h5⟩ := ih (q - (s * l.qty).toNat) hrest
      refine ⟨?_, ?_, h3, h4, ?_⟩
      · have : ((q - (s * l.qty).toNat : Nat) : Int) = (q : Int) - s * l.qty := by omega
        rw [this] at h1
        rcases hs with rfl | rfl <;> omega
      · rw [h2]; grind
      · omega

/-- Ledger of one account and symbol. Money fields are in money units. -/
structure Ledger where
  lots : List Lot := []
  cash : Int
  realized : Int := 0
  fees : Int := 0
  deriving Repr, Inhabited

def Ledger.pos (L : Ledger) : Int := lotsQty L.lots

inductive Outcome where
  | filled (qty : Nat)
  | cancelled
  deriving Repr, DecidableEq, Inhabited

/-- Executed quantity: `none` cancels (reduce-only that would not close),
otherwise a reduce-only fill is clamped to `|position|`. -/
def execQty (pos : Int) (f : Fill) : Option Nat :=
  if f.reduceOnly then
    if (0 < pos ∧ f.side = .sell) ∨ (pos < 0 ∧ f.side = .buy) then
      some (min f.qty pos.natAbs)
    else none
  else some f.qty

/-- Apply an executed quantity `q` in direction `d` (`1` buy, `-1` sell) at money-per-unit
price `px` with `fee`. -/
def applyD (L : Ledger) (d : Int) (q : Nat) (px fee : Int) : Ledger :=
  let cash := L.cash - d * q * px - fee
  let fees := L.fees + fee
  if L.pos * d < 0 then
    let r := consume (-d) px q L.lots
    { lots := r.1 ++ (if r.2.2 = 0 then [] else [⟨d * r.2.2, px⟩]),
      cash, realized := L.realized + r.2.1, fees }
  else
    { lots := L.lots ++ (if q = 0 then [] else [⟨d * q, px⟩]),
      cash, realized := L.realized, fees }

def applyQty (L : Ledger) (side : Side) (q : Nat) (px fee : Int) : Ledger :=
  applyD L side.sign q px fee

/-- Fee of a fill in money units: `price · qty · bps` (= Python `price·qty·bps/10000`). -/
def feeOf (price : Int) (q : Nat) (bps : Int) : Int := price * q * bps

def step (L : Ledger) (f : Fill) : Ledger × Outcome :=
  match execQty L.pos f with
  | none => (L, .cancelled)
  | some q => (applyQty L f.side q (f.price * moneyScale) (feeOf f.price q f.feeBps), .filled q)

def run (L : Ledger) : List Fill → Ledger
  | [] => L
  | f :: fs => run (step L f).1 fs

def outcomes (L : Ledger) : List Fill → List Outcome
  | [] => []
  | f :: fs => (step L f).2 :: outcomes (step L f).1 fs

/-! ## Invariants -/

/-- Accounting invariant: lots uniform, and cash + cost basis = initial + realized − fees. -/
def Inv (initial : Int) (L : Ledger) : Prop :=
  Uniform L.lots ∧ L.cash + basis L.lots = initial + L.realized - L.fees

theorem sign_cases (side : Side) : side.sign = 1 ∨ side.sign = -1 := by
  cases side <;> simp [Side.sign]

theorem lotsQty_directed_pos (ls : List Lot) (h : Directed 1 ls) : 0 ≤ lotsQty ls := by
  induction ls with
  | nil => simp [lotsQty]
  | cons l ls ih =>
    have := h l (by simp)
    have := ih (fun x hx => h x (by simp [hx]))
    simp only [lotsQty]; omega

theorem lotsQty_directed_neg (ls : List Lot) (h : Directed (-1) ls) : lotsQty ls ≤ 0 := by
  induction ls with
  | nil => simp [lotsQty]
  | cons l ls ih =>
    have := h l (by simp)
    have := ih (fun x hx => h x (by simp [hx]))
    simp only [lotsQty]; omega

theorem directed_nil_of_qty_zero (s : Int) (hs : s = 1 ∨ s = -1) (ls : List Lot)
    (h : Directed s ls) (hq : lotsQty ls = 0) : ls = [] := by
  cases ls with
  | nil => rfl
  | cons l ls =>
    exfalso
    have hl := h l (by simp)
    have hr : Directed s ls := fun x hx => h x (by simp [hx])
    simp only [lotsQty] at hq
    rcases hs with rfl | rfl
    · have := lotsQty_directed_pos ls hr; omega
    · have := lotsQty_directed_neg ls hr; omega

theorem directed_append (s : Int) (a b : List Lot) (ha : Directed s a) (hb : Directed s b) :
    Directed s (a ++ b) := by
  intro x hx
  rcases List.mem_append.mp hx with h | h
  · exact ha x h
  · exact hb x h

/-- When the position and the fill direction `d` are opposite, every lot points along `-d`. -/
theorem closing_directed (ls : List Lot) (d : Int) (hd : d = 1 ∨ d = -1)
    (hu : Uniform ls) (hc : lotsQty ls * d < 0) : Directed (-d) ls := by
  rcases hu with h | h
  · have := lotsQty_directed_pos ls h
    rcases hd with rfl | rfl
    · have : lotsQty ls * 1 = lotsQty ls := by omega
      omega
    · simpa using h
  · have := lotsQty_directed_neg ls h
    rcases hd with rfl | rfl
    · simpa using h
    · have : lotsQty ls * -1 = - lotsQty ls := by omega
      omega

theorem one_directed (px : Int) (d : Int) (n : Nat) (hn : 0 < n) (hd : d = 1 ∨ d = -1) :
    Directed d [⟨d * n, px⟩] := by
  intro x hx; simp at hx; subst hx; rcases hd with rfl | rfl <;> simp <;> omega

/-- The new position after executing `q` in direction `d` is `pos + d · q`. -/
theorem applyD_pos (L : Ledger) (d : Int) (q : Nat) (px fee : Int) (hd : d = 1 ∨ d = -1)
    (hu : Uniform L.lots) : (applyD L d q px fee).pos = L.pos + d * q := by
  unfold applyD Ledger.pos
  simp only
  split
  · rename_i hc
    have hdir := closing_directed L.lots d hd hu hc
    have hneg : -d = 1 ∨ -d = -1 := by omega
    obtain ⟨h1, -, -, -, -⟩ := consume_spec (-d) px hneg L.lots q hdir
    simp only [lotsQty_append]
    split
    · rename_i h0; rw [h0] at h1; simp only [lotsQty]
      rcases hd with rfl | rfl <;> omega
    · simp only [lotsQty]
      rcases hd with rfl | rfl <;> omega
  · simp only [lotsQty_append]
    split
    · rename_i h0; simp [lotsQty, h0]
    · simp [lotsQty]

theorem applyQty_pos (L : Ledger) (side : Side) (q : Nat) (px fee : Int) (hu : Uniform L.lots) :
    (applyQty L side q px fee).pos = L.pos + side.sign * q :=
  applyD_pos L side.sign q px fee (sign_cases side) hu

/-- Executing a fill preserves the accounting invariant. -/
theorem applyD_inv (initial : Int) (L : Ledger) (d : Int) (q : Nat) (px fee : Int)
    (hd : d = 1 ∨ d = -1) (h : Inv initial L) : Inv initial (applyD L d q px fee) := by
  obtain ⟨hu, hc⟩ := h
  unfold applyD
  simp only [Ledger.pos] at *
  split
  · rename_i hcl
    have hdir := closing_directed L.lots d hd hu hcl
    have hneg : -d = 1 ∨ -d = -1 := by omega
    obtain ⟨h1, h2, h3, h4, h5⟩ := consume_spec (-d) px hneg L.lots q hdir
    constructor
    · split
      · simp only [List.append_nil]
        rcases hd with rfl | rfl
        · exact Or.inr h3
        · exact Or.inl (by simpa using h3)
      · rename_i h0
        have hnil := h4 (by omega)
        rw [hnil]
        simp only [List.nil_append]
        rcases hd with rfl | rfl
        · exact Or.inl (one_directed px 1 _ (by omega) (by simp))
        · exact Or.inr (one_directed px (-1) _ (by omega) (by simp))
    · simp only [basis_append]
      split
      · rename_i h0
        rw [h0] at h1
        simp only [basis]
        rcases hd with rfl | rfl <;> grind
      · rename_i h0
        have hnil := h4 (by omega)
        rw [hnil] at h1 h2 ⊢
        simp only [basis, lotsQty] at h1 h2 ⊢
        rcases hd with rfl | rfl <;> grind
  · rename_i hncl
    constructor
    · split
      · simpa using hu
      · rename_i h0
        have hq : 0 < q := by omega
        rcases hu with hu | hu
        · rcases hd with rfl | rfl
          · exact Or.inl (directed_append _ _ _ hu (one_directed px 1 q hq (by simp)))
          · have := lotsQty_directed_pos _ hu
            have hz : lotsQty L.lots = 0 := by omega
            rw [directed_nil_of_qty_zero 1 (by simp) _ hu hz]
            exact Or.inr (one_directed px (-1) q hq (by simp))
        · rcases hd with rfl | rfl
          · have := lotsQty_directed_neg _ hu
            have hz : lotsQty L.lots = 0 := by omega
            rw [directed_nil_of_qty_zero (-1) (by simp) _ hu hz]
            exact Or.inl (one_directed px 1 q hq (by simp))
          · exact Or.inr (directed_append _ _ _ hu (one_directed px (-1) q hq (by simp)))
    · simp only [basis_append]
      split
      · rename_i h0; subst h0; simp [basis]; omega
      · simp only [basis]; grind

theorem applyQty_inv (initial : Int) (L : Ledger) (side : Side) (q : Nat) (px fee : Int)
    (h : Inv initial L) : Inv initial (applyQty L side q px fee) :=
  applyD_inv initial L side.sign q px fee (sign_cases side) h

theorem step_inv (initial : Int) (L : Ledger) (f : Fill) (h : Inv initial L) :
    Inv initial (step L f).1 := by
  unfold step
  split
  · exact h
  · exact applyQty_inv initial L _ _ _ _ h

theorem run_inv (initial : Int) (L : Ledger) (fs : List Fill) (h : Inv initial L) :
    Inv initial (run L fs) := by
  induction fs generalizing L with
  | nil => exact h
  | cons f fs ih => exact ih _ (step_inv initial L f h)

def Ledger.init (cash : Int) : Ledger := { cash }

theorem init_inv (cash : Int) : Inv cash (Ledger.init cash) := by
  refine ⟨Or.inl (by simp [Directed, Ledger.init]), ?_⟩
  simp [Ledger.init, basis]

/-! ## (a) Conservation -/

/-- **Conservation.** For any fill sequence from a fresh account and any mark price
(money per qty unit): cash + position · mark = initial + realized + unrealized − fees. -/
theorem conservation (initial mark : Int) (fs : List Fill) :
    let L := run (Ledger.init initial) fs
    L.cash + L.pos * mark = initial + L.realized + unrealized mark L.lots - L.fees := by
  have h := (run_inv initial _ fs (init_inv initial)).2
  simp only [Ledger.pos, unrealized_eq]
  grind

/-! ## (b) Closing a position fully -/

/-- **Full close.** If a fill of `|position|` units on the opposite side is executed at
`px`, the position becomes 0, no lot remains, and realized PnL grows by exactly the sum
of the per-lot PnLs at `px`. -/
theorem full_close (initial : Int) (L : Ledger) (side : Side) (px fee : Int)
    (h : Inv initial L) (hopp : L.pos * side.sign < 0) :
    let L' := applyQty L side L.pos.natAbs px fee
    L'.pos = 0 ∧ L'.lots = [] ∧ L'.realized = L.realized + lotPnls px L.lots := by
  obtain ⟨hu, -⟩ := h
  have hd := sign_cases side
  unfold applyQty
  generalize side.sign = d at *
  simp only [Ledger.pos] at hopp ⊢
  have hdir := closing_directed L.lots d hd hu hopp
  have hneg : -d = 1 ∨ -d = -1 := by omega
  obtain ⟨h1, h2, h3, h4, h5⟩ := consume_spec (-d) px hneg L.lots (lotsQty L.lots).natAbs hdir
  generalize hr : consume (-d) px (lotsQty L.lots).natAbs L.lots = r at *
  obtain ⟨rest, real, left⟩ := r
  simp only at h1 h2 h3 h4 h5
  have hleft : left = 0 := by
    rcases Nat.eq_zero_or_pos left with h0 | hpos
    · exact h0
    · have hnil := h4 hpos
      subst hnil
      simp only [lotsQty] at h1
      rcases hd with rfl | rfl <;> omega
  subst hleft
  have hzero : lotsQty rest = 0 := by rcases hd with rfl | rfl <;> omega
  have hnil := directed_nil_of_qty_zero _ hneg _ h3 hzero
  subst hnil
  unfold applyD
  simp only [Ledger.pos, hopp, if_true, hr, List.append_nil]
  refine ⟨by simp [lotsQty], by simp, ?_⟩
  simp only [lotPnls, unrealized_eq, h2, lotsQty, basis, Int.sub_zero]

/-! ## (c) Order of fills within a timestamp does not change the final quantity -/

def signedQty (fs : List Fill) : Int :=
  match fs with
  | [] => 0
  | f :: fs => f.side.sign * f.qty + signedQty fs

theorem run_pos_plain (L : Ledger) (fs : List Fill) (hu : Uniform L.lots)
    (hplain : ∀ f ∈ fs, f.reduceOnly = false) :
    (run L fs).pos = L.pos + signedQty fs := by
  induction fs generalizing L with
  | nil => simp [run, signedQty]
  | cons f fs ih =>
    have hf := hplain f (by simp)
    have hstep : (step L f).1 = applyQty L f.side f.qty (f.price * moneyScale)
        (feeOf f.price f.qty f.feeBps) := by
      simp [step, execQty, hf]
    have hu' : Uniform (step L f).1.lots := by
      rw [hstep]
      exact (applyQty_inv (L.cash + basis L.lots - L.realized + L.fees) L f.side f.qty _ _
        ⟨hu, by omega⟩).1
    simp only [run, signedQty]
    rw [ih _ hu' (fun g hg => hplain g (by simp [hg])), hstep, applyQty_pos _ _ _ _ _ hu]
    omega

theorem signedQty_perm {fs gs : List Fill} (h : fs.Perm gs) : signedQty fs = signedQty gs := by
  induction h with
  | nil => rfl
  | cons x _ ih => simp only [signedQty, ih]
  | swap x y l => simp only [signedQty]; omega
  | trans _ _ ih1 ih2 => rw [ih1, ih2]

/-- **Commutativity.** Any reordering of plain (non reduce-only) fills — e.g. fills that
share one exchange timestamp — gives the same final position. -/
theorem final_qty_perm (L : Ledger) (fs gs : List Fill) (hu : Uniform L.lots)
    (hp : fs.Perm gs) (hplain : ∀ f ∈ fs, f.reduceOnly = false) :
    (run L fs).pos = (run L gs).pos := by
  rw [run_pos_plain L fs hu hplain,
      run_pos_plain L gs hu (fun g hg => hplain g (hp.mem_iff.mpr hg)), signedQty_perm hp]

/-- Reduce-only fills are NOT order independent: the clamp depends on the position at the
time of the fill. Python sorts fills of one timestamp by id, so the order is fixed. -/
theorem reduce_only_order_matters :
    let buy : Fill := { side := .buy, qty := 1, price := 100, feeBps := 0 }
    let ro : Fill := { side := .sell, qty := 1, price := 100, feeBps := 0, reduceOnly := true }
    (run (Ledger.init 0) [buy, ro]).pos = 0 ∧ (run (Ledger.init 0) [ro, buy]).pos = 1 := by
  decide

/-! ## (d) Reduce-only never flips the position -/

/-- **Reduce-only.** A reduce-only fill keeps the sign of the position (or makes it 0) and
never increases its size. -/
theorem reduce_only_no_flip (L : Ledger) (f : Fill) (hu : Uniform L.lots) (hro : f.reduceOnly = true) :
    let P' := (step L f).1.pos
    (0 ≤ L.pos → 0 ≤ P') ∧ (L.pos ≤ 0 → P' ≤ 0) ∧ P'.natAbs ≤ L.pos.natAbs := by
  unfold step execQty
  simp only [hro, if_true]
  by_cases hcl : (0 < L.pos ∧ f.side = .sell) ∨ (L.pos < 0 ∧ f.side = .buy)
  · simp only [hcl, if_true]
    rw [applyQty_pos _ _ _ _ _ hu]
    rcases hcl with ⟨hp, hs⟩ | ⟨hp, hs⟩ <;> rw [hs] <;> simp [Side.sign] <;> omega
  · simp only [hcl, if_false]
    omega

/-! ## (e) OCO: at most one child of a TP/SL pair fills -/

inductive OStatus where
  | working
  | filled
  | cancelled
  deriving Repr, DecidableEq, Inhabited

inductive Leg where
  | tp
  | sl
  deriving Repr, DecidableEq, Inhabited

structure Oco where
  tp : OStatus := .working
  sl : OStatus := .working
  deriving Repr, DecidableEq, Inhabited

/-- Event: a child fills (only if still working); its sibling is cancelled (`OCO`). -/
def Oco.fill (o : Oco) : Leg → Oco
  | .tp => if o.tp = .working then { tp := .filled, sl := if o.sl = .working then .cancelled else o.sl } else o
  | .sl => if o.sl = .working then { sl := .filled, tp := if o.tp = .working then .cancelled else o.tp } else o

/-- Event: the position became flat — all working reduce-only children are cancelled. -/
def Oco.flat (o : Oco) : Oco :=
  { tp := if o.tp = .working then .cancelled else o.tp,
    sl := if o.sl = .working then .cancelled else o.sl }

inductive OEvent where
  | fill (leg : Leg)
  | flat
  deriving Repr, DecidableEq

def Oco.apply (o : Oco) : OEvent → Oco
  | .fill leg => o.fill leg
  | .flat => o.flat

def Oco.runEvents (o : Oco) : List OEvent → Oco
  | [] => o
  | e :: es => (o.apply e).runEvents es

def OcoInv (o : Oco) : Prop :=
  (o.tp = .filled → o.sl = .cancelled) ∧ (o.sl = .filled → o.tp = .cancelled)

theorem ocoInv_apply (o : Oco) (e : OEvent) (h : OcoInv o) : OcoInv (o.apply e) := by
  obtain ⟨h1, h2⟩ := h
  rcases o with ⟨tp, sl⟩
  cases e with
  | fill leg =>
    cases leg <;> cases tp <;> cases sl <;> simp_all [Oco.apply, Oco.fill, OcoInv]
  | flat => cases tp <;> cases sl <;> simp_all [Oco.apply, Oco.flat, OcoInv]

theorem ocoInv_run (o : Oco) (es : List OEvent) (h : OcoInv o) : OcoInv (o.runEvents es) := by
  induction es generalizing o with
  | nil => exact h
  | cons e es ih => exact ih _ (ocoInv_apply o e h)

/-- **OCO.** Whatever happens, the two children of one entry never both fill. -/
theorem oco_at_most_one (es : List OEvent) :
    let o := ({} : Oco).runEvents es
    ¬ (o.tp = .filled ∧ o.sl = .filled) := by
  intro o ⟨htp, hsl⟩
  have := (ocoInv_run {} es (by simp [OcoInv])).1 htp
  simp_all [o]

/-! ### Price-driven OCO, mirroring `paper_engine.match` for the TP (limit) / SL (stop) pair

The children are created after the entry fill with no stored book, so the TP is a
resting limit with unknown queue: it fills only on a trade strictly *through* its price,
at its price (maker). The SL is a stop-market: it triggers on a trade at or through the
trigger and fills at the worse of trigger and trade price (taker). Within one trade the
TP is examined first (it is created first). -/

/-- Exit side is the opposite of the entry side. -/
def tpHit (exit : Side) (tp p : Int) : Bool :=
  match exit with
  | .sell => decide (p > tp)
  | .buy => decide (p < tp)

def slHit (exit : Side) (sl p : Int) : Bool :=
  match exit with
  | .sell => decide (p ≤ sl)
  | .buy => decide (p ≥ sl)

def slFillPrice (exit : Side) (sl p : Int) : Int :=
  match exit with
  | .sell => min sl p
  | .buy => max sl p

/-- One stored trade at price `p`. Returns the new state and an optional fill. -/
def ocoTrade (exit : Side) (tp sl p : Int) (o : Oco) : Oco × Option (Leg × Int) :=
  if o.tp = .working ∧ tpHit exit tp p then (o.fill .tp, some (.tp, tp))
  else if o.sl = .working ∧ slHit exit sl p then (o.fill .sl, some (.sl, slFillPrice exit sl p))
  else (o, none)

def ocoRun (exit : Side) (tp sl : Int) (o : Oco) : List Int → Oco × Option (Leg × Int)
  | [] => (o, none)
  | p :: ps =>
    let r := ocoTrade exit tp sl p o
    match r.2 with
    | some x => ((ocoRun exit tp sl r.1 ps).1, some x)
    | none => ocoRun exit tp sl r.1 ps

theorem ocoTrade_inv (exit : Side) (tp sl p : Int) (o : Oco) (h : OcoInv o) :
    OcoInv (ocoTrade exit tp sl p o).1 := by
  unfold ocoTrade
  split
  · exact ocoInv_apply o (.fill .tp) h
  · split
    · exact ocoInv_apply o (.fill .sl) h
    · exact h

theorem ocoRun_inv (exit : Side) (tp sl : Int) (ps : List Int) (o : Oco) (h : OcoInv o) :
    OcoInv (ocoRun exit tp sl o ps).1 := by
  induction ps generalizing o with
  | nil => exact h
  | cons p ps ih =>
    simp only [ocoRun]
    split <;> exact ih _ (ocoTrade_inv exit tp sl p o h)

/-- **OCO, price-driven.** Over any sequence of stored trades, TP and SL never both fill. -/
theorem ocoRun_at_most_one (exit : Side) (tp sl : Int) (ps : List Int) :
    let o := (ocoRun exit tp sl {} ps).1
    ¬ (o.tp = .filled ∧ o.sl = .filled) := by
  intro o ⟨htp, hsl⟩
  have := (ocoRun_inv exit tp sl ps {} (by simp [OcoInv])).1 htp
  simp_all [o]

end TradeLean.Accounting
