"""Durable fleet-wide lifecycle operations.

Global state always dominates node-local intent.  STOP snapshots the pre-stop
node state so RESUME never wakes a node that the operator had already stopped.
DELETE is fail-closed: CONTROL must remain alive until every target agent has
accepted its purge command.
"""
import json, uuid
from functools import wraps
from .control_plane import insert_command
from .runtime_gate import set_runtime_state, runtime_state


def _serialized(operation):
    """Keep the gate, operation and queued commands in one transaction."""
    @wraps(operation)
    async def run(pool, *args, **kwargs):
        async with pool.acquire() as con:
            async with con.transaction():
                await con.execute("SET LOCAL lock_timeout = '5s'")
                await con.execute("SELECT pg_advisory_xact_lock(734106029)")
                return await operation(con, *args, **kwargs)
    return run


def _json_value(value, default):
    """Normalize asyncpg JSON/JSONB values at the database boundary.

    The current asyncpg connection returns jsonb as JSON text unless a
    custom codec is registered.  Fleet lifecycle code must therefore
    accept both decoded Python values and JSON strings.
    """
    if value is None:
        return default

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return default

    return value

async def ensure_fleet_schema(pool):
    await pool.execute("""CREATE TABLE IF NOT EXISTS fleet_operations(
      id uuid PRIMARY KEY, action text NOT NULL, status text NOT NULL,
      requested_by text NOT NULL, snapshot jsonb NOT NULL DEFAULT '{}'::jsonb,
      targets jsonb NOT NULL DEFAULT '[]'::jsonb,
      created_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz,
      details jsonb NOT NULL DEFAULT '{}'::jsonb)""")
    await pool.execute("""CREATE INDEX IF NOT EXISTS fleet_operations_status_idx
      ON fleet_operations(action,status,created_at DESC)""")

async def latest_operation(pool, action=None):
    await ensure_fleet_schema(pool)
    if action:
        row=await pool.fetchrow("SELECT * FROM fleet_operations WHERE action=$1 ORDER BY created_at DESC LIMIT 1",action)
    else:
        row=await pool.fetchrow("SELECT * FROM fleet_operations ORDER BY created_at DESC LIMIT 1")
    return dict(row) if row else None

async def _registered_targets(pool,nodes):
    # Fail closed: an unavailable credential registry cannot be interpreted
    # as an empty set of offline nodes, especially during fleet DELETE.
    rows=await pool.fetch("SELECT node_id FROM agent_credentials WHERE revoked_at IS NULL ORDER BY node_id")
    return sorted(set(nodes) | {r["node_id"] for r in rows})

async def _last_local_intent(pool,nid,node):
    if node:
        return {"operator_stopped":bool(node.get("operator_stopped",False)),
                "bootstrap_paused":bool(node.get("bootstrap_paused",False))}
    row=await pool.fetchrow("""SELECT action FROM agent_commands
      WHERE node_id=$1 AND action IN ('stop','start','pause','resume') AND status='done'
      ORDER BY completed_at DESC NULLS LAST LIMIT 1""",nid)
    action=row["action"] if row else "start"
    return {"operator_stopped":action=="stop","bootstrap_paused":action=="pause",
            "inferred_offline":True}

async def _fleet_stop(pool,nodes,requested_by):
    await ensure_fleet_schema(pool)
    current=await runtime_state(pool)
    if current["state"]=="PAUSED":
        return {"state":"PAUSED","commands":[],"already":True}
    snapshot={}
    targets=await _registered_targets(pool,nodes)
    for nid in targets:
        # Preserve local intent, including offline registered nodes where possible.
        snapshot[nid]=await _last_local_intent(pool,nid,nodes.get(nid))
    op=uuid.uuid4()
    await pool.execute("""INSERT INTO fleet_operations(id,action,status,requested_by,snapshot,targets)
      VALUES($1,'STOP','RUNNING',$2,$3::jsonb,$4::jsonb)""",op,str(requested_by),json.dumps(snapshot),json.dumps(targets))
    # Gate first: no heartbeat race can re-enable market work while commands fan out.
    await set_runtime_state(pool,"STOPPING",requested_by,"global STOP fanout")
    commands=[]
    for nid in targets:
        commands.append((nid,await insert_command(pool,nid,"stop",{"scope":"fleet","operation_id":str(op)})))
    return {"state":"STOPPING","operation_id":str(op),"commands":commands}

async def _fleet_resume(pool,nodes,requested_by):
    await ensure_fleet_schema(pool)
    prev=await latest_operation(pool,"STOP")
    snapshot=_json_value((prev or {}).get("snapshot"), {})
    if not isinstance(snapshot, dict):
        snapshot={}
    op=uuid.uuid4(); targets=await _registered_targets(pool,nodes)
    await pool.execute("""INSERT INTO fleet_operations(id,action,status,requested_by,snapshot,targets)
      VALUES($1,'RESUME','RUNNING',$2,$3::jsonb,$4::jsonb)""",op,str(requested_by),json.dumps(snapshot),json.dumps(targets))
    commands=[]
    # Restore local intent before opening the global gate. Already-stopped nodes stay stopped.
    for nid in targets:
        before=snapshot.get(nid,{})
        if before.get("operator_stopped"):
            continue
        action="pause" if before.get("bootstrap_paused") else "start"
        commands.append((nid,await insert_command(pool,nid,action,{"scope":"fleet","operation_id":str(op)})))
    await set_runtime_state(pool,"RESUMING",requested_by,"global RESUME fanout")
    return {"state":"RESUMING","operation_id":str(op),"commands":commands,"preserved_stopped":[n for n,v in snapshot.items() if v.get("operator_stopped")]}

@_serialized
async def begin_fleet_delete(pool,nodes,requested_by):
    await ensure_fleet_schema(pool)
    existing=await latest_operation(pool,"DELETE")
    if existing and existing["status"] in ("WAITING","READY_CONTROL_PURGE"):
        return {"operation_id":str(existing["id"]),"targets":existing["targets"],"existing":True}
    targets=await _registered_targets(pool,nodes)
    op=uuid.uuid4()
    await _supersede(pool,"STOP")
    await _supersede(pool,"RESUME")
    await set_runtime_state(pool,"DELETING",requested_by,"global DELETE pending")
    await pool.execute("""INSERT INTO fleet_operations(id,action,status,requested_by,targets)
      VALUES($1,'DELETE','WAITING',$2,$3::jsonb)""",op,str(requested_by),json.dumps(targets))
    commands=[]
    for nid in targets:
        commands.append((nid,await insert_command(pool,nid,"uninstall",{"purge_data":True,"scope":"fleet-delete","operation_id":str(op)})))
    return {"operation_id":str(op),"targets":targets,"commands":commands}

async def fleet_delete_status(pool,operation_id):
    await ensure_fleet_schema(pool)
    op=await pool.fetchrow("SELECT * FROM fleet_operations WHERE id=$1::uuid",operation_id)
    if not op: return None
    targets=_json_value(op["targets"], [])
    if not isinstance(targets, list):
        targets=[]
    rows=await pool.fetch("""SELECT node_id,status,error FROM agent_commands
      WHERE action='uninstall' AND payload->>'operation_id'=$1""",str(operation_id))
    by={r["node_id"]:dict(r) for r in rows}
    pending=[n for n in targets if by.get(n,{}).get("status")!="done"]
    failed={n:by[n].get("error") for n in targets if by.get(n,{}).get("status")=="failed"}
    status="READY_CONTROL_PURGE" if not pending and not failed else "WAITING"
    await pool.execute("UPDATE fleet_operations SET status=$2,details=$3::jsonb WHERE id=$1::uuid",
                       str(operation_id),status,json.dumps({"pending":pending,"failed":failed}))
    return {"status":status,"pending":pending,"failed":failed,"targets":targets}


async def _reconcile_fleet_operation(pool):
    """Advance STOP/RESUME only after every required node command ACKs."""
    await ensure_fleet_schema(pool)
    op=await pool.fetchrow("""SELECT * FROM fleet_operations
      WHERE action IN ('STOP','RESUME') AND status='RUNNING'
      ORDER BY created_at DESC LIMIT 1""")
    if not op:
        return None
    action=op["action"]; oid=str(op["id"])
    rows=await pool.fetch("""SELECT node_id,action,status,error FROM agent_commands
      WHERE payload->>'operation_id'=$1 AND payload->>'scope'='fleet'""",oid)
    by={r["node_id"]:dict(r) for r in rows}
    snapshot=_json_value(op["snapshot"], {})
    targets=_json_value(op["targets"], [])
    if not isinstance(snapshot, dict):
        snapshot={}
    if not isinstance(targets, list):
        targets=[]
    if action=="STOP":
        required=list(targets)
    else:
        required=[n for n in targets if not (snapshot.get(n) or {}).get("operator_stopped")]
    failed={n:by[n].get("error") for n in required if by.get(n,{}).get("status")=="failed"}
    pending=[n for n in required if by.get(n,{}).get("status")!="done"]
    if failed:
        await pool.execute("UPDATE fleet_operations SET status='FAILED',details=$2::jsonb WHERE id=$1",
                           op["id"],json.dumps({"pending":pending,"failed":failed}))
        # Fail closed. Never open ACTIVE on a partial resume.
        await set_runtime_state(pool,"STOPPED","system","fleet operation failed")
        return {"action":action,"status":"FAILED","pending":pending,"failed":failed}
    if pending:
        return {"action":action,"status":"RUNNING","pending":pending,"failed":{}}
    final_state="STOPPED" if action=="STOP" else "ACTIVE"
    await set_runtime_state(pool,final_state,"system",f"global {action} acknowledged")
    await pool.execute("UPDATE fleet_operations SET status='DONE',completed_at=now(),details=$2::jsonb WHERE id=$1",
                       op["id"],json.dumps({"pending":[],"failed":{}}))
    return {"action":action,"status":"DONE","pending":[],"failed":{},"state":final_state}


async def _supersede(pool,action):
    await pool.execute("""UPDATE fleet_operations SET status='SUPERSEDED',completed_at=now()
      WHERE action=$1 AND status='RUNNING'""",action)


async def _fleet_view(pool):
    """Gate state and the latest STOP/RESUME, after reconciling acknowledgements."""
    await _reconcile_fleet_operation(pool)
    state=await runtime_state(pool)
    op=await latest_operation(pool)
    when=state.get("updated_at")
    return {"state":state["state"],"reason":state.get("reason"),
            "requested_by":state.get("requested_by"),
            "updated_at":when.isoformat() if hasattr(when,"isoformat") else None,
            "operation":None if not op else {"action":op["action"],"status":op["status"],
                                             "created_at":op["created_at"].isoformat()}}


@_serialized
async def pause_fleet(pool,nodes,requested_by):
    """Pause everything now. The gate leaves ACTIVE before any PC is told, so no
    new download, live collection or Math job starts from this moment; the PCs
    then stop their collectors and acknowledge (STOPPING -> STOPPED). A resume
    still waiting for acknowledgements is superseded, so it cannot reopen ACTIVE
    behind the pause."""
    await ensure_fleet_schema(pool)
    current=(await runtime_state(pool))["state"]
    if current not in ("STOPPED","STOPPING","PAUSED","DELETING"):
        await _supersede(pool,"RESUME")
        await _fleet_stop(pool,nodes,requested_by)
    return await _fleet_view(pool)


@_serialized
async def resume_fleet(pool,nodes,requested_by,*,expected_state=None):
    """Start (from INFRA_ONLY) or resume everything. ACTIVE opens only once every
    PC acknowledged; a PC the operator had stopped by hand stays stopped."""
    await ensure_fleet_schema(pool)
    current=(await runtime_state(pool))["state"]
    if expected_state is not None and current != expected_state:
        raise ValueError(f"fleet state changed to {current}")
    if current=="DELETING":
        raise ValueError("fleet delete in progress")
    if current not in ("ACTIVE","RESUMING"):
        await _supersede(pool,"STOP")
        await _fleet_resume(pool,nodes,requested_by)
    return await _fleet_view(pool)


@_serialized
async def fleet_stop(pool, nodes, requested_by):
    if (await runtime_state(pool))["state"] in ("STOPPED", "STOPPING", "PAUSED", "DELETING"):
        return {"commands": [], "already": True}
    await _supersede(pool, "RESUME")
    return await _fleet_stop(pool, nodes, requested_by)


@_serialized
async def fleet_resume(pool, nodes, requested_by):
    state = (await runtime_state(pool))["state"]
    if state == "DELETING":
        raise ValueError("fleet delete in progress")
    if state in ("ACTIVE", "RESUMING"):
        return {"commands": [], "already": True}
    await _supersede(pool, "STOP")
    return await _fleet_resume(pool, nodes, requested_by)


reconcile_fleet_operation = _serialized(_reconcile_fleet_operation)
fleet_view = _serialized(_fleet_view)
