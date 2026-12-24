/-!
# Properties of transforms used by Math

All statements are over `Int` (fixed point: prices in ticks, log-prices scaled to
integers). They are statements about the *model*; Python evaluates the same
formulas in binary64 floats (`math.log`, `/`), which is not covered here.

Used in:
* `series_composition._run`: `returns = [(log b − log a)·10000 for consecutive closes]`,
  `momentum = mean(returns)` — telescoping (`sum_diffs`, `window_additive`);
* `market_math` volatility features: windows `rows[index+1-window : index+1]`,
  `max(high) − min(low)` range, true range — `win_*`, `range_*`, `trueRange_*`.
-/
namespace TradeLean.Transforms

/-! ## Telescoping of log-returns -/

/-- Consecutive differences `x(i+1) − x(i)` for `i ∈ [a, a+n)`. -/
def diffs (x : Nat → Int) (a : Nat) : Nat → List Int
  | 0 => []
  | n + 1 => diffs x a n ++ [x (a + n + 1) - x (a + n)]

def sumL : List Int → Int
  | [] => 0
  | y :: ys => y + sumL ys

theorem sumL_append (a b : List Int) : sumL (a ++ b) = sumL a + sumL b := by
  induction a with
  | nil => simp [sumL]
  | cons y ys ih => simp only [List.cons_append, sumL, ih]; omega

/-- **Telescoping.** The sum of `n` consecutive (log-)returns starting at `a` equals the
total (log-)return `x(a+n) − x(a)`. -/
theorem sum_diffs (x : Nat → Int) (a n : Nat) : sumL (diffs x a n) = x (a + n) - x a := by
  induction n with
  | zero => simp [diffs, sumL]
  | succ n ih =>
    simp only [diffs, sumL_append, ih, sumL]
    have : a + (n + 1) = a + n + 1 := by omega
    rw [this]; omega

/-- **Additivity of return windows.** The return over `[a, a+m+n]` is the return over
`[a, a+m]` plus the return over `[a+m, a+m+n]`. -/
theorem window_additive (x : Nat → Int) (a m n : Nat) :
    sumL (diffs x a (m + n)) = sumL (diffs x a m) + sumL (diffs x (a + m) n) := by
  rw [sum_diffs, sum_diffs, sum_diffs]
  have : a + (m + n) = a + m + n := by omega
  rw [this]; omega

/-! ## Rolling windows depend only on their window -/

/-- The window of length `w` ending at index `i` (Python `rows[i+1-w : i+1]`, for `w ≤ i+1`). -/
def win (x : Nat → Int) (w i : Nat) : List Int :=
  (List.range w).map fun j => x (i + 1 - w + j)

/-- Any function of the window. -/
def rolling (f : List Int → Int) (x : Nat → Int) (w i : Nat) : Int := f (win x w i)

/-- **Window locality.** A rolling statistic at `i` depends only on the `w` values
`x(i+1−w) … x(i)`. -/
theorem rolling_window_only (f : List Int → Int) (x y : Nat → Int) (w i : Nat) (hw : w ≤ i + 1)
    (h : ∀ j, i + 1 - w ≤ j → j ≤ i → x j = y j) : rolling f x w i = rolling f y w i := by
  unfold rolling win
  congr 1
  apply List.map_congr_left
  intro j hj
  rw [List.mem_range] at hj
  exact h _ (by omega) (by omega)

/-- **Prefix only (causality).** A rolling statistic at `i` never reads data after `i`. -/
theorem rolling_prefix_only (f : List Int → Int) (x y : Nat → Int) (w i : Nat) (hw : w ≤ i + 1)
    (h : ∀ j, j ≤ i → x j = y j) : rolling f x w i = rolling f y w i :=
  rolling_window_only f x y w i hw (fun j _ hj => h j hj)

/-! ## Max / min / range estimators -/

/-- Maximum of a non-empty list given as head and tail. -/
def maxOf (a : Int) : List Int → Int
  | [] => a
  | b :: bs => max a (maxOf b bs)

def minOf (a : Int) : List Int → Int
  | [] => a
  | b :: bs => min a (minOf b bs)

theorem le_maxOf (a : Int) (bs : List Int) : ∀ y ∈ a :: bs, y ≤ maxOf a bs := by
  induction bs generalizing a with
  | nil => intro y hy; simp at hy; subst hy; simp [maxOf]
  | cons b bs ih =>
    intro y hy
    simp only [List.mem_cons] at hy
    simp only [maxOf]
    rcases hy with rfl | hy
    · omega
    · have := ih b y (by simpa using hy); omega

theorem minOf_le (a : Int) (bs : List Int) : ∀ y ∈ a :: bs, minOf a bs ≤ y := by
  induction bs generalizing a with
  | nil => intro y hy; simp at hy; subst hy; simp [minOf]
  | cons b bs ih =>
    intro y hy
    simp only [List.mem_cons] at hy
    simp only [minOf]
    rcases hy with rfl | hy
    · omega
    · have := ih b y (by simpa using hy); omega

theorem maxOf_mem (a : Int) (bs : List Int) : maxOf a bs ∈ a :: bs := by
  induction bs generalizing a with
  | nil => simp [maxOf]
  | cons b bs ih =>
    simp only [maxOf]
    by_cases h : a ≤ maxOf b bs
    · rw [Int.max_eq_right h]; exact List.mem_cons_of_mem _ (ih b)
    · rw [Int.max_eq_left (by omega)]; simp

theorem minOf_mem (a : Int) (bs : List Int) : minOf a bs ∈ a :: bs := by
  induction bs generalizing a with
  | nil => simp [minOf]
  | cons b bs ih =>
    simp only [minOf]
    by_cases h : a ≤ minOf b bs
    · rw [Int.min_eq_left h]; simp
    · rw [Int.min_eq_right (by omega)]; exact List.mem_cons_of_mem _ (ih b)

/-- **Max is monotone under enlarging the window.** If every value of window `W` occurs in
window `W'`, the max of `W` is at most the max of `W'`. -/
theorem maxOf_mono_subset (a : Int) (bs : List Int) (a' : Int) (bs' : List Int)
    (h : ∀ y ∈ a :: bs, y ∈ a' :: bs') : maxOf a bs ≤ maxOf a' bs' :=
  le_maxOf a' bs' _ (h _ (maxOf_mem a bs))

theorem minOf_mono_subset (a : Int) (bs : List Int) (a' : Int) (bs' : List Int)
    (h : ∀ y ∈ a :: bs, y ∈ a' :: bs') : minOf a' bs' ≤ minOf a bs :=
  minOf_le a' bs' _ (h _ (minOf_mem a bs))

/-- Pointwise `≤` of two lists of equal length. -/
def LeAll : List Int → List Int → Prop
  | [], [] => True
  | a :: as, b :: bs => a ≤ b ∧ LeAll as bs
  | _, _ => False

/-- **Max is monotone in the data.** Raising every value never lowers the max. -/
theorem maxOf_mono_pointwise (bs : List Int) : ∀ (a a' : Int) (bs' : List Int), a ≤ a' →
    LeAll bs bs' → maxOf a bs ≤ maxOf a' bs' := by
  induction bs with
  | nil =>
    intro a a' bs' ha h
    cases bs' with
    | nil => simpa [maxOf]
    | cons _ _ => simp [LeAll] at h
  | cons b bs ih =>
    intro a a' bs' ha h
    cases bs' with
    | nil => simp [LeAll] at h
    | cons b' bs' =>
      simp only [LeAll] at h
      simp only [maxOf]
      have := ih b b' bs' h.1 h.2
      omega

/-- Window range `max(high) − min(low)`. -/
def range (h0 l0 : Int) (hs ls : List Int) : Int := maxOf h0 hs - minOf l0 ls

/-- **Range is non-negative** whenever every bar has `low ≤ high`. -/
theorem range_nonneg (h0 l0 : Int) (hs ls : List Int) (hhl : l0 ≤ h0) :
    0 ≤ range h0 l0 hs ls := by
  unfold range
  have := le_maxOf h0 hs h0 (by simp)
  have := minOf_le l0 ls l0 (by simp)
  omega

/-- **Range is monotone under enlarging the window.** -/
theorem range_mono_subset (h0 l0 h0' l0' : Int) (hs ls hs' ls' : List Int)
    (hh : ∀ y ∈ h0 :: hs, y ∈ h0' :: hs') (hl : ∀ y ∈ l0 :: ls, y ∈ l0' :: ls') :
    range h0 l0 hs ls ≤ range h0' l0' hs' ls' := by
  unfold range
  have := maxOf_mono_subset h0 hs h0' hs' hh
  have := minOf_mono_subset l0 ls l0' ls' hl
  omega

/-- True range `max(high − low, |high − prev|, |low − prev|)`. -/
def trueRange (high low prev : Int) : Int :=
  max (high - low) (max (Int.natAbs (high - prev) : Int) (Int.natAbs (low - prev) : Int))

/-- **True range dominates the bar range** and is non-negative. -/
theorem trueRange_ge (high low prev : Int) (h : low ≤ high) :
    high - low ≤ trueRange high low prev ∧ 0 ≤ trueRange high low prev := by
  unfold trueRange; omega

end TradeLean.Transforms
