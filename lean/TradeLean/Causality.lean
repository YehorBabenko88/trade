/-!
# Causality of a composition graph of series methods

Mirrors the METHODS DAG of `math/python/math_backtest/research/series_composition.py`
(and any typed registry with `lag_bars`): a node reads its parents' series, a node
without parents reads a stored input series.

Times are bar indices (`Int`). Each node has
* `parents` — indices of parent nodes;
* `delay`   — the node reads its inputs (parents or, for a source, the stored
  series) only at times `≤ t - delay`. `0` = same bar, `1` = one bar late, and a
  NEGATIVE delay is a look-ahead (e.g. the forward label `target = r[t+1]`);
* `lag`     — the declared availability lag: the claim that the node's value at
  `t` depends only on stored inputs at times `≤ t - lag`.

The checker `isCausal` accepts a graph when it is indexed topologically (every
parent has a smaller index — this also excludes cycles and dangling parents) and
every node's declared lag is at most its minimal cumulative path delay. Its
soundness theorem `isCausal_sound` says: for ANY node operations, two input
histories that agree up to `t - lag v` give the same value of `v` at `t`.
-/
namespace TradeLean.Causality

structure Node where
  parents : List Nat := []
  delay : Int := 0
  lag : Nat := 0
  deriving Repr, Inhabited, DecidableEq

structure Graph where
  nodes : List Node
  deriving Repr, Inhabited

def Graph.size (g : Graph) : Nat := g.nodes.length

def Graph.node (g : Graph) (v : Nat) : Node := g.nodes.getD v default

/-- A node operation: any function of its (masked) input histories. -/
abbrev Ops := Nat → List (Int → Int) → Int

/-- Stored input series, one per source node. -/
abbrev Inputs := Nat → Int → Int

/-- Mask a history at `cutoff`: values after it are invisible (replaced by 0). -/
def mask (cutoff : Int) (x : Int → Int) : Int → Int := fun s => if s ≤ cutoff then x s else 0

/-- Value of node `v` at time `t`, evaluated with `fuel` levels of recursion. -/
def eval (g : Graph) (ops : Ops) (inp : Inputs) : Nat → Nat → Int → Int
  | 0, _, _ => 0
  | k + 1, v, t =>
    let nd := g.node v
    let cut := t - nd.delay
    if nd.parents = [] then ops v [mask cut (inp v)]
    else ops v (nd.parents.map fun p => mask cut (fun s => eval g ops inp k p s))

/-- Minimum of optional delays; `none` = "+∞" (no dependency on stored inputs). -/
def omin : Option Int → Option Int → Option Int
  | none, b => b
  | a, none => a
  | some a, some b => some (min a b)

def ominList : List (Option Int) → Option Int
  | [] => none
  | a :: as => omin a (ominList as)

/-- Minimal cumulative delay from `v` to any stored input along any path (fuel-bounded). -/
def minDelay (g : Graph) : Nat → Nat → Option Int
  | 0, _ => none
  | k + 1, v =>
    let nd := g.node v
    if nd.parents = [] then some nd.delay
    else (ominList (nd.parents.map fun p => minDelay g k p)).map (nd.delay + ·)

/-- Two input histories agree up to time `c` (no constraint when `c = +∞`). -/
def AgreeUpTo (inp inp' : Inputs) : Option Int → Prop
  | none => True
  | some c => ∀ src s, s ≤ c → inp src s = inp' src s

/-- Semantic causality: the value of `v` at `t` depends only on inputs at times `≤ t - L`. -/
def CausalAt (g : Graph) (fuel : Nat) (v : Nat) (L : Int) : Prop :=
  ∀ (ops : Ops) (inp inp' : Inputs) (t : Int),
    (∀ src s, s ≤ t - L → inp src s = inp' src s) → eval g ops inp fuel v t = eval g ops inp' fuel v t

theorem ominList_le (xs : List (Option Int)) (c : Int) (h : some c ∈ xs) :
    ∃ m, ominList xs = some m ∧ m ≤ c := by
  induction xs with
  | nil => simp at h
  | cons a as ih =>
    simp only [List.mem_cons] at h
    rcases h with h | h
    · subst h
      cases has : ominList as with
      | none => exact ⟨c, by simp [ominList, omin, has], Int.le_refl c⟩
      | some b => exact ⟨min c b, by simp [ominList, omin, has], Int.min_le_left c b⟩
    · obtain ⟨m, hm, hle⟩ := ih h
      cases a with
      | none => exact ⟨m, by simp [ominList, omin, hm], hle⟩
      | some a => exact ⟨min a m, by simp [ominList, omin, hm], by omega⟩

/-- The core lemma: agreement up to `t - minDelay` forces equal values (by fuel induction).
This is the statement "a composition of causal nodes is causal". -/
theorem eval_agree (g : Graph) (ops : Ops) (inp inp' : Inputs) :
    ∀ (k v : Nat) (t : Int), AgreeUpTo inp inp' ((minDelay g k v).map (t - ·)) →
      eval g ops inp k v t = eval g ops inp' k v t := by
  intro k
  induction k with
  | zero => intro v t _; rfl
  | succ k ih =>
    intro v t h
    simp only [eval, minDelay] at h ⊢
    split
    · rename_i hps
      simp only [hps, if_true, Option.map, AgreeUpTo] at h
      congr 2
      funext s
      simp only [mask]
      split
      · exact h v s (by omega)
      · rfl
    · rename_i hps
      simp only [hps, if_false] at h
      congr 1
      apply List.map_congr_left
      intro p hp
      funext s
      simp only [mask]
      split
      · rename_i hs
        apply ih
        cases hmp : minDelay g k p with
        | none => simp [AgreeUpTo]
        | some c =>
          obtain ⟨m, hm, hle⟩ := ominList_le ((g.node v).parents.map fun p => minDelay g k p) c
            (List.mem_map.mpr ⟨p, hp, hmp⟩)
          rw [hm] at h
          simp only [Option.map, AgreeUpTo] at h ⊢
          intro src s' hs'
          exact h src s' (by omega)
      · rfl

/-- **Composition of causal nodes is causal.** If every parent of `v` is causal with lag
`Lₚ` (at fuel `k`), and `v` reads its parents up to `t - delay`, then `v` (at fuel `k+1`)
is causal with lag `delay + min Lₚ`. -/
theorem causal_compose (g : Graph) (k v : Nat) (ps : List Nat) (hps : (g.node v).parents = ps)
    (hne : ps ≠ []) (L : Nat → Int) (hpar : ∀ p ∈ ps, CausalAt g k p (L p))
    (m : Int) (hm : ∀ p ∈ ps, m ≤ L p) :
    CausalAt g (k + 1) v ((g.node v).delay + m) := by
  intro ops inp inp' t h
  simp only [eval]
  split
  · rename_i h0; rw [h0] at hps; exact absurd hps.symm hne
  · rw [hps]
    congr 1
    apply List.map_congr_left
    intro p hp
    funext s
    simp only [mask]
    split
    · apply hpar p hp
      intro src s' hs'
      have := hm p hp
      exact h src s' (by omega)
    · rfl

/-- Causality at a smaller lag follows from causality at a larger one. -/
theorem causalAt_mono (g : Graph) (k v : Nat) (L L' : Int) (h : CausalAt g k v L) (hle : L' ≤ L) :
    CausalAt g k v L' := by
  intro ops inp inp' t hagree
  exact h ops inp inp' t (fun src s hs => hagree src s (by omega))

/-- Minimal delay gives semantic causality. -/
theorem causal_of_minDelay (g : Graph) (k v : Nat) (L : Int)
    (h : ∀ c, minDelay g k v = some c → L ≤ c) : CausalAt g k v L := by
  intro ops inp inp' t hagree
  apply eval_agree
  cases hm : minDelay g k v with
  | none => simp [AgreeUpTo]
  | some c =>
    have := h c hm
    simp only [Option.map, AgreeUpTo]
    intro src s hs
    exact hagree src s (by omega)

/-- Every parent precedes its child (topological indexing: no cycles, no dangling parent). -/
def topological (g : Graph) : Bool :=
  (List.range g.size).all fun v => (g.node v).parents.all fun p => decide (p < v)

def lagOk (g : Graph) (v : Nat) : Bool :=
  match minDelay g g.size v with
  | none => true
  | some c => decide (((g.node v).lag : Int) ≤ c)

/-- The checker. -/
def isCausal (g : Graph) : Bool :=
  topological g && (List.range g.size).all fun v => lagOk g v

/-- **Soundness of `isCausal`.** Every node of an accepted graph is semantically causal
with its declared lag: for any node operations and any two input histories that agree up
to `t - lag v`, the value of `v` at `t` is the same. -/
theorem isCausal_sound (g : Graph) (h : isCausal g = true) (v : Nat) (hv : v < g.size) :
    CausalAt g g.size v (g.node v).lag := by
  simp only [isCausal, Bool.and_eq_true, List.all_eq_true, List.mem_range] at h
  have hl := h.2 v hv
  apply causal_of_minDelay
  intro c hc
  simp only [lagOk, hc] at hl
  simpa using hl

/-- In a topological graph every parent of `v` is a smaller index. -/
theorem topological_parent (g : Graph) (h : topological g = true) (v : Nat) (hv : v < g.size)
    (p : Nat) (hp : p ∈ (g.node v).parents) : p < v := by
  simp only [topological, List.all_eq_true, List.mem_range, decide_eq_true_eq] at h
  exact h v hv p hp

/-- **Fuel independence.** In a topological graph the value of `v` does not depend on the
fuel once it exceeds `v`: `eval` at fuel `g.size` is the value of the DAG. -/
theorem eval_fuel_stable (g : Graph) (ht : topological g = true) (ops : Ops) (inp : Inputs) :
    ∀ (v : Nat), v < g.size → ∀ (k : Nat) (t : Int), v < k →
      eval g ops inp k v t = eval g ops inp (v + 1) v t := by
  intro v
  induction v using Nat.strongRecOn with
  | ind v ih =>
    intro hv k t hk
    obtain ⟨k', rfl⟩ : ∃ k', k = k' + 1 := ⟨k - 1, by omega⟩
    simp only [eval]
    split
    · rfl
    · congr 1
      apply List.map_congr_left
      intro p hp
      funext s
      simp only [mask]
      split
      · have hpv : p < v := topological_parent g ht v hv p hp
        rw [ih p hpv (by omega) k' s (by omega), ih p hpv (by omega) v s (by omega)]
      · rfl

end TradeLean.Causality
