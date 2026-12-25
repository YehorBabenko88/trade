KEYS=("telegram_cursor","cluster_config","active_model","scheduler_generation","leader_epoch","runtime_policy")

async def build_replica(pool):
    # Built on every agent heartbeat: one round trip, not one per key.
    rows=await pool.fetch("""SELECT state_key,value,version FROM replicated_control_state
      WHERE state_key=ANY($1::text[])""",list(KEYS))
    found={r["state_key"]:r for r in rows}
    state={}
    for key in KEYS:
        row=found.get(key)
        if not row:continue
        state[key]={"_version":int(row["version"]),"value":row["value"]}
    # Composite generation must advance when any key changes; deterministic version vector prevents ambiguity.
    vector=";".join(f"{k}:{(state.get(k) or {}).get('_version',0)}" for k in KEYS)
    generation=sum((i+1)*int((state.get(k) or {}).get("_version",0)) for i,k in enumerate(KEYS))
    return {"version":generation,"version_vector":vector,"state":state}
