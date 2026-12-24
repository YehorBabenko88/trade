import Lean
/-!
# Axiom policy check

`#assert_trade_axioms` walks every declaration of the `TradeLean` modules (and of the
current file) and fails unless each one depends only on the allowed axioms
`propext`, `Classical.choice`, `Quot.sound`. In particular `sorryAx` (any `sorry`),
`Lean.ofReduceBool` (`native_decide`) and user-declared `axiom`s are rejected.
On success it prints `AXIOMS_OK <n>`; on failure it reports each offending
declaration and its axiom and raises an error.
-/
namespace TradeLean.AxiomCheck
open Lean Elab Command

def allowedAxioms : List Name := [``propext, ``Classical.choice, ``Quot.sound]

def inScope (env : Environment) (n : Name) : Bool :=
  match env.getModuleIdxFor? n with
  | some idx => (`TradeLean).isPrefixOf (env.header.moduleNames[idx.toNat]!)
  | none => true

def scopedDecls (env : Environment) : Array Name :=
  env.constants.fold (init := #[]) fun acc n _ =>
    if inScope env n && !n.isInternal then acc.push n else acc

elab "#assert_trade_axioms" : command => do
  let env ← getEnv
  let names := (scopedDecls env).qsort Name.lt
  let mut bad : Array String := #[]
  for n in names do
    let axs ← liftCoreM <| collectAxioms n
    for a in axs do
      unless allowedAxioms.contains a do
        bad := bad.push s!"{n} depends on {a}"
  if bad.isEmpty then
    logInfo m!"AXIOMS_OK {names.size}"
  else
    throwError m!"AXIOMS_FORBIDDEN\n{String.intercalate "\n" bad.toList}"

end TradeLean.AxiomCheck
