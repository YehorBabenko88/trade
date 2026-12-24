import TradeLean.Accounting
import TradeLean.Causality
/-!
# Test vectors computed by the verified Lean definitions

Run: `lake env lean --run TradeLean/Vectors.lean vectors` (from `lean/`).
Writes `accounting.json`, `oco.json`, `causality.json`. The Python tests
(`grid/tests/test_lean_vectors_accounting.py`, `math/tests/test_lean_vectors_causality.py`)
read the committed files; CI regenerates them and fails on any diff.

Everything here is deterministic (a fixed-seed LCG), so the files are reproducible.
-/
namespace TradeLean.Vectors
open TradeLean.Accounting TradeLean.Causality

/-! ## Deterministic pseudo-random numbers -/

abbrev Gen := StateM Nat

def rand (n : Nat) : Gen Nat := do
  let s ← get
  let s' := (s * 6364136223846793005 + 1442695040888963407) % 18446744073709551616
  set s'
  return (s' / 8589934592) % (max n 1)

def pick {α} [Inhabited α] (xs : List α) : Gen α := do
  let i ← rand xs.length
  return xs.getD i default

def range (lo hi : Int) : Gen Int := do
  let i ← rand (hi - lo + 1).toNat
  return lo + i

/-! ## JSON -/

def jStr (s : String) : String := "\"" ++ s ++ "\""
def jInt (i : Int) : String := toString i
def jBool (b : Bool) : String := if b then "true" else "false"
def jArr (xs : List String) : String := "[" ++ ", ".intercalate xs ++ "]"
def jObj (kv : List (String × String)) : String :=
  "{" ++ ", ".intercalate (kv.map fun (k, v) => jStr k ++ ": " ++ v) ++ "}"
def jOpt (o : Option Int) : String := match o with | none => "null" | some i => jInt i

def sideStr : Side → String
  | .buy => "buy"
  | .sell => "sell"

def fillJson (f : Fill) : String :=
  jObj [("side", jStr (sideStr f.side)), ("qty", jInt f.qty), ("price", jInt f.price),
        ("fee_bps", jInt f.feeBps), ("reduce_only", jBool f.reduceOnly)]

def lotJson (l : Lot) : String := jArr [jInt l.qty, jInt l.price]

/-! ## Accounting vectors -/

def ledgerJson (L : Ledger) (initial mark : Int) : String :=
  let mk := mark * moneyScale
  jObj [("position", jInt L.pos), ("cash", jInt L.cash), ("realized", jInt L.realized),
        ("fees", jInt L.fees), ("unrealized", jInt (unrealized mk L.lots)),
        ("basis", jInt (basis L.lots)),
        ("equity_at_mark", jInt (L.cash + L.pos * mk)),
        ("conservation_rhs", jInt (initial + L.realized + unrealized mk L.lots - L.fees)),
        ("lots", jArr (L.lots.map lotJson))]

def outcomeJson (o : Outcome) (f : Fill) : String :=
  match o with
  | .filled q => jObj [("status", jStr "FILLED"), ("qty", jInt q),
                       ("fee", jInt (feeOf f.price q f.feeBps))]
  | .cancelled => jObj [("status", jStr "CANCELLED")]

def accountingCase (name : String) (initial mark : Int) (fs : List Fill) : String :=
  let L := run (Ledger.init initial) fs
  let outs := outcomes (Ledger.init initial) fs
  jObj [("name", jStr name), ("initial", jInt initial), ("mark", jInt mark),
        ("fills", jArr (fs.map fillJson)),
        ("expected", jObj [("outcomes", jArr ((outs.zip fs).map fun (o, f) => outcomeJson o f)),
                           ("ledger", ledgerJson L initial mark)])]

def initialCash : Int := 1000000 * moneyScale

def mkFill (side : Side) (qty : Nat) (price : Int) (bps : Int := 6) (ro : Bool := false) : Fill :=
  { side, qty, price, feeBps := bps, reduceOnly := ro }

def handAccounting : List String :=
  [ accountingCase "long_round_trip" initialCash 100
      [mkFill .buy 2 100, mkFill .sell 2 103],
    accountingCase "short_round_trip" initialCash 100
      [mkFill .sell 3 100 2, mkFill .buy 3 97 2],
    accountingCase "flip_long_to_short" initialCash 99
      [mkFill .buy 2 100, mkFill .sell 5 101],
    accountingCase "reduce_only_without_position_is_cancelled" initialCash 100
      [mkFill .sell 1 100 6 true],
    accountingCase "reduce_only_clamped_to_position" initialCash 100
      [mkFill .buy 2 100, mkFill .sell 5 104 6 true, mkFill .sell 1 104 6 true],
    accountingCase "reduce_only_same_side_is_cancelled" initialCash 100
      [mkFill .buy 2 100, mkFill .buy 1 101 6 true],
    accountingCase "partial_close_open_remainder" initialCash 107
      [mkFill .buy 1 100, mkFill .buy 1 104, mkFill .sell 1 106],
    accountingCase "average_cost_divides_by_three" initialCash 12
      [mkFill .buy 1 10 0, mkFill .buy 2 11 0, mkFill .sell 3 12 0],
    accountingCase "zero_fee_scale_check" initialCash 50
      [mkFill .buy 7 50 0, mkFill .sell 7 49 0] ]

def randomFill : Gen Fill := do
  let side ← pick [Side.buy, Side.sell]
  let qty ← range 1 5
  let price ← range 90 110
  let bps ← pick [(0 : Int), 2, 5, 6, 10]
  let ro ← rand 4
  return mkFill side qty.toNat price bps (ro == 0)

def randomAccounting (n : Nat) : Gen (List String) := do
  let mut out := []
  for i in [0:n] do
    let len ← range 1 10
    let mut fs := []
    for _ in [0:len.toNat] do
      fs := fs ++ [← randomFill]
    let mark ← range 90 110
    out := out ++ [accountingCase s!"random_{i}" initialCash mark fs]
  return out

/-! ## OCO vectors (entry with TP/SL children, mirroring `paper_engine.match`) -/

def statusStr : OStatus → String
  | .working => "WORKING"
  | .filled => "FILLED"
  | .cancelled => "CANCELLED"

def legStr : Leg → String
  | .tp => "tp"
  | .sl => "sl"

structure OcoCase where
  name : String
  entrySide : Side
  qty : Nat
  entry : Int
  tp : Int
  sl : Int
  prices : List Int
  takerBps : Int := 6
  makerBps : Int := 2

def ocoJson (c : OcoCase) : String :=
  let exit := c.entrySide.opposite
  let (o, fill) := ocoRun exit c.tp c.sl {} c.prices
  let entryFill : Fill := mkFill c.entrySide c.qty c.entry c.takerBps
  let exitFills : List Fill := match fill with
    | none => []
    | some (.tp, px) => [mkFill exit c.qty px c.makerBps true]
    | some (.sl, px) => [mkFill exit c.qty px c.takerBps true]
  let L := run (Ledger.init initialCash) (entryFill :: exitFills)
  jObj [("name", jStr c.name), ("entry_side", jStr (sideStr c.entrySide)), ("qty", jInt c.qty),
        ("entry", jInt c.entry), ("tp", jInt c.tp), ("sl", jInt c.sl),
        ("prices", jArr (c.prices.map jInt)), ("taker_bps", jInt c.takerBps),
        ("maker_bps", jInt c.makerBps), ("initial", jInt initialCash),
        ("expected", jObj [
          ("tp_status", jStr (statusStr o.tp)), ("sl_status", jStr (statusStr o.sl)),
          ("fill_leg", match fill with | none => "null" | some (l, _) => jStr (legStr l)),
          ("fill_price", match fill with | none => "null" | some (_, p) => jInt p),
          ("ledger", ledgerJson L initialCash c.entry)])]

def handOco : List OcoCase :=
  [ { name := "long_tp_through", entrySide := .buy, qty := 2, entry := 100, tp := 103, sl := 97,
      prices := [101, 102, 104, 90] },
    { name := "long_tp_touch_only_never_fills", entrySide := .buy, qty := 1, entry := 100, tp := 103,
      sl := 97, prices := [103, 103, 102] },
    { name := "long_sl_gap_paid_in_full", entrySide := .buy, qty := 1, entry := 100, tp := 103,
      sl := 98, prices := [99, 95, 110] },
    { name := "short_sl_at_trigger", entrySide := .sell, qty := 3, entry := 100, tp := 96,
      sl := 102, prices := [101, 102, 90] },
    { name := "short_tp_through", entrySide := .sell, qty := 1, entry := 100, tp := 96,
      sl := 104, prices := [97, 95] },
    { name := "inverted_levels_tp_examined_first", entrySide := .buy, qty := 1, entry := 100,
      tp := 95, sl := 99, prices := [98] } ]

def randomOco (n : Nat) : Gen (List OcoCase) := do
  let mut out := []
  for i in [0:n] do
    let side ← pick [Side.buy, Side.sell]
    let qty ← range 1 4
    let entry ← range 95 105
    let a ← range 1 4
    let b ← range 1 4
    let (tp, sl) := if side == .buy then (entry + a, entry - b) else (entry - a, entry + b)
    let len ← range 1 8
    let mut p := entry
    let mut ps := []
    for _ in [0:len.toNat] do
      p := p + (← range (-3) 3)
      ps := ps ++ [p]
    out := out ++ [{ name := s!"random_{i}", entrySide := side, qty := qty.toNat, entry, tp, sl,
                     prices := ps }]
  return out

/-! ## Causality vectors -/

def nodeJson (n : Node) : String :=
  jObj [("parents", jArr (n.parents.map fun (p : Nat) => toString p)), ("delay", jInt n.delay),
        ("lag", jInt n.lag)]

def causalityCase (name : String) (g : Graph) : String :=
  jObj [("name", jStr name), ("nodes", jArr (g.nodes.map nodeJson)),
        ("expected", jObj [("is_causal", jBool (isCausal g)), ("topological", jBool (topological g)),
          ("min_delay", jArr ((List.range g.size).map fun v => jOpt (minDelay g g.size v)))])]

/-- A miniature of `series_composition`: returns(0), momentum(1)=f(returns),
shape(2)=f(returns), turn(3)=f(shape), trend(4)=f(momentum, turn). -/
def compositionGraph : Graph :=
  { nodes := [{}, { parents := [0] }, { parents := [0] }, { parents := [2] }, { parents := [1, 3] }] }

def handCausality : List String :=
  [ causalityCase "composition_same_bar" compositionGraph,
    causalityCase "forward_label_is_look_ahead"
      { nodes := [{}, { parents := [0] }, { parents := [0], delay := -1 }] },
    causalityCase "declared_lag_needs_delay"
      { nodes := [{}, { parents := [0], lag := 1 }] },
    causalityCase "declared_lag_met_by_delay"
      { nodes := [{}, { parents := [0], delay := 1, lag := 1 }, { parents := [1], lag := 1 }] },
    causalityCase "lag_is_min_over_paths"
      { nodes := [{}, { parents := [0], delay := 2 }, { parents := [0, 1], lag := 1 }] },
    causalityCase "cycle_rejected"
      { nodes := [{}, { parents := [2] }, { parents := [1] }] },
    causalityCase "self_loop_rejected" { nodes := [{ parents := [0] }] },
    causalityCase "dangling_parent_rejected" { nodes := [{}, { parents := [5] }] },
    causalityCase "source_with_availability_lag"
      { nodes := [{ delay := 1, lag := 1 }, { parents := [0], lag := 1 }] },
    causalityCase "empty_graph" { nodes := [] } ]

def randomGraph : Gen Graph := do
  let n ← range 1 7
  let mut nodes := []
  for v in [0:n.toNat] do
    let k ← if v == 0 then pure 0 else rand 4
    let mut ps := []
    for _ in [0:k] do
      let forward ← rand 10
      let p ← if forward == 0 then rand n.toNat else rand (max v 1)
      unless ps.contains p do ps := ps ++ [p]
    let delay ← pick [(-1 : Int), 0, 0, 0, 0, 1, 1, 2]
    let lag ← pick [(0 : Nat), 0, 0, 1, 2]
    nodes := nodes ++ [{ parents := ps, delay, lag : Node }]
  return { nodes }

def randomCausality (n : Nat) : Gen (List String) := do
  let mut out := []
  for i in [0:n] do
    out := out ++ [causalityCase s!"random_{i}" (← randomGraph)]
  return out

def document (schema : String) (cases : List String) (extra : List (String × String) := []) : String :=
  "{\n  " ++ jStr "schema" ++ ": " ++ jStr schema ++ ",\n  " ++
  String.join (extra.map fun (k, v) => jStr k ++ ": " ++ v ++ ",\n  ") ++
  jStr "generator" ++ ": " ++ jStr "lean/TradeLean/Vectors.lean" ++ ",\n  " ++
  jStr "cases" ++ ": [\n    " ++ ",\n    ".intercalate cases ++ "\n  ]\n}\n"

def build : Gen (String × String × String) := do
  let acc ← randomAccounting 60
  let ocos ← randomOco 40
  let caus ← randomCausality 60
  let money := [("money_scale", jInt moneyScale)]
  return (document "trade-lean.accounting.v1" (handAccounting ++ acc) money,
          document "trade-lean.oco.v1" ((handOco ++ ocos).map ocoJson) money,
          document "trade-lean.causality.v1" (handCausality ++ caus))

end TradeLean.Vectors

def main (args : List String) : IO Unit := do
  let dir : System.FilePath := args.headD "vectors"
  IO.FS.createDirAll dir
  let ((acc, oco, caus), _) := TradeLean.Vectors.build.run 20261224
  IO.FS.writeFile (dir / "accounting.json") acc
  IO.FS.writeFile (dir / "oco.json") oco
  IO.FS.writeFile (dir / "causality.json") caus
  IO.println s!"wrote {dir}/accounting.json, oco.json, causality.json"
