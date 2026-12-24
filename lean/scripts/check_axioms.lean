import TradeLean
import TradeLean.Proposed
import TradeLean.Vectors
/-! Axiom policy gate. Run from `lean/`: `lake env lean scripts/check_axioms.lean`.
Exits non-zero unless every declaration of every `TradeLean` module (proofs,
accepted proposals and the vector generator) depends only on `propext`,
`Classical.choice` and `Quot.sound`: no `sorryAx`, no `Lean.ofReduceBool`
(`native_decide`), no user `axiom`. The headline theorems are listed for review. -/

#print axioms TradeLean.Accounting.conservation
#print axioms TradeLean.Accounting.full_close
#print axioms TradeLean.Accounting.final_qty_perm
#print axioms TradeLean.Accounting.reduce_only_no_flip
#print axioms TradeLean.Accounting.oco_at_most_one
#print axioms TradeLean.Accounting.ocoRun_at_most_one
#print axioms TradeLean.Causality.isCausal_sound
#print axioms TradeLean.Causality.causal_compose
#print axioms TradeLean.Causality.eval_fuel_stable
#print axioms TradeLean.Transforms.window_additive
#print axioms TradeLean.Transforms.rolling_prefix_only
#print axioms TradeLean.Transforms.range_mono_subset

#assert_trade_axioms
