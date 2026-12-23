import asyncio
import json, logging, secrets, time, os, pathlib, subprocess
from datetime import datetime, timedelta, timezone
import aiohttp
from .config import settings
from .control_plane import enqueue_command
from .db_stats import database_stats
from .retention import cleanup_all
from .update_protocol import start_canary
from .control_replication import telegram_cursor,commit_telegram_cursor
from .fleet_health import fleet_health
from .pilot_state import pilot_state,expansion_ready,mark_expansion_notified
from .retention_plan import cleanup_plan
from .retention import RETENTION_DEFAULTS
from .telegram_idempotency import admit_update,finish_update,PUBLIC_OPERATIONS
from .telegram_health_notifications import notify_node_health,notification_status
from .ha_status import ha_status
from .runtime_gate import runtime_state
from .fleet_control import fleet_stop,fleet_resume,begin_fleet_delete,fleet_delete_status,latest_operation,reconcile_fleet_operation,resume_fleet
from .start_readiness import start_readiness
from .enrollment import create_enrollment_token
from .server_pilot import begin_server_pilot_validation
from .system_lifecycle import get_phase,phase_capabilities

log=logging.getLogger("telegram")
_pending_confirms={}

def _decode_command_result(value):
    if not value:
        return {}
    if isinstance(value,dict):
        return value
    if isinstance(value,str):
        try:
            decoded=json.loads(value)
        except (TypeError,ValueError):
            return {"message":value}
        return decoded if isinstance(decoded,dict) else {"message":value}
    return {"message":str(value)}

# Explicit bounded read-only surface until authenticated ControlAPI integration.
# Raw logs and enrollment tokens are intentionally excluded.
_READ_ONLY_OPERATIONS=PUBLIC_OPERATIONS


def allowed(chat_id,user_id=None,operation=None):
    raw={x.strip() for x in settings.telegram_allowed_chat_ids.split(",") if x.strip()}
    if str(chat_id) not in raw or type(user_id) is not int or not 0<user_id<2**63:
        return False
    if operation not in _READ_ONLY_OPERATIONS:
        return False
    try:
        encoded=os.environ.get("TELEGRAM_OPERATION_USER_IDS", "{}")
        if len(encoded)>16384:
            return False
        policy=json.loads(encoded)
    except (TypeError,ValueError):
        return False
    if not isinstance(policy,dict) or len(policy)>len(PUBLIC_OPERATIONS) or any(key not in PUBLIC_OPERATIONS for key in policy):
        return False
    users=policy.get(operation)
    return (isinstance(users,list) and len(users)<=1000 and all(type(uid) is int and 0<uid<2**63 for uid in users)
            and user_id in users)

def _node_keyboard(nid):
    return {"inline_keyboard":[
      [{"text":"⏸ PAUSE","callback_data":f"node:pause:{nid}"},{"text":"▶ START","callback_data":f"node:start:{nid}"}],
      [{"text":"⏹ STOP","callback_data":f"node:stop:{nid}"},{"text":"⏯ RESUME","callback_data":f"node:resume:{nid}"}],
      [{"text":"🔄 RESTART","callback_data":f"node:restart:{nid}"},{"text":"📄 LOGS","callback_data":f"node:logs:{nid}"}],
      [{"text":"🗑 УДАЛИТЬ АГЕНТ","callback_data":f"node:uninstall:{nid}"},{"text":"⬅ ВСЕ АГЕНТЫ","callback_data":"fleet:nodes"}]
    ]}

def _nodes_keyboard(nodes):
    rows=[[{"text":f"🖥 {nid}","callback_data":f"node:show:{nid}"}] for nid in sorted(nodes)]
    rows.append([{"text":"⬅ ГЛАВНОЕ МЕНЮ","callback_data":"fleet:menu"}])
    return {"inline_keyboard":rows}

def _main_keyboard():
    return {"inline_keyboard":[
      [{"text":"⚙ УПРАВЛЕНИЕ","callback_data":"menu:ops"}],
      [{"text":"📈 СИМУЛЯЦИЯ","callback_data":"menu:sim"},{"text":"🔬 НАУКА","callback_data":"menu:science"}],
      [{"text":"ℹ ОБЩЕЕ СОСТОЯНИЕ","callback_data":"fleet:system"}]
    ]}

def _ops_keyboard():
    return {"inline_keyboard":[
      [{"text":"▶ НАЧАТЬ","callback_data":"fleet:begin"},{"text":"⏹ СТОП","callback_data":"fleet:stop"}],
      [{"text":"⏯ ПРОДОЛЖИТЬ","callback_data":"fleet:resume"},{"text":"🗑 УДАЛИТЬ","callback_data":"fleet:delete"}],
      [{"text":"🖥 АГЕНТЫ","callback_data":"fleet:nodes"},{"text":"🩺 HEALTH","callback_data":"menu:health"}],
      [{"text":"⬅ ГЛАВНОЕ МЕНЮ","callback_data":"fleet:menu"}]
    ]}

def _sim_keyboard():
    return {"inline_keyboard":[
      [{"text":"📊 СТАТУС","callback_data":"sim:status"},{"text":"🧪 RUNS","callback_data":"sim:runs"}],
      [{"text":"✅ PASSED","callback_data":"sim:passed"},{"text":"⏳ WAITING OOS","callback_data":"sim:waiting"}],
      [{"text":"⬅ ГЛАВНОЕ МЕНЮ","callback_data":"fleet:menu"}]
    ]}

def _science_keyboard():
    return {"inline_keyboard":[
      [{"text":"🔬 СТАТУС","callback_data":"science:status"},{"text":"💡 ОТКРЫТИЯ","callback_data":"science:discoveries"}],
      [{"text":"⛏ MINING","callback_data":"science:mining"},{"text":"📚 HISTORY","callback_data":"science:history"}],
      [{"text":"❌ ОТКЛОНЕНО","callback_data":"science:rejected"},{"text":"🧭 PHASE","callback_data":"science:phase"}],
      [{"text":"⬅ ГЛАВНОЕ МЕНЮ","callback_data":"fleet:menu"}]
    ]}

async def _tg_api(session,method,body=None,params=None,retries=2):
    url=f"https://api.telegram.org/bot{settings.telegram_bot_token}/{method}"
    for attempt in range(retries+1):
        request=session.post(url,json=body) if body is not None else session.get(url,params=params)
        async with request as r:
            try:data=await r.json()
            except Exception:data={}
            if r.status==429 and attempt<retries:
                retry_after=min(30,max(1,int((data.get("parameters") or {}).get("retry_after",2))))
                await asyncio.sleep(retry_after)
                continue
            if r.status>=400 or data.get("ok") is not True:
                raise RuntimeError(f"Telegram API {method} failed: HTTP {r.status}")
            return data
    raise RuntimeError(f"Telegram API {method} retry budget exhausted")

async def tg_send(session,chat_id,text,reply_markup=None):
    body={"chat_id":chat_id,"text":text[:4000]}
    if reply_markup: body["reply_markup"]=reply_markup
    await _tg_api(session,"sendMessage",body=body)

def _node_line(nid,n,now):
    age=max(0,int(now-float(n.get("last_seen",0))))
    state="ONLINE" if age < settings.heartbeat_seconds*3 else "OFFLINE"
    return f"{nid}: {state}, v={n.get('agent_version','?')}, cpu={n.get('cpu_pct','?')}%, ram={n.get('ram_pct','?')}%, seen={age}s"

def _pretty_bytes(value):
    try: n=max(0,float(value or 0))
    except (TypeError,ValueError): return "?"
    units=("B","KB","MB","GB","TB")
    for unit in units:
        if n<1024 or unit==units[-1]:
            return f"{n:.1f} {unit}" if unit!="B" else f"{int(n)} B"
        n/=1024

def _healthy_canary(nodes):
    now=time.time()
    candidates=[]
    for nid,n in nodes.items():
        if now-float(n.get("last_seen",0)) >= settings.heartbeat_seconds*3: continue
        cpu=float(n.get("cpu_pct",100) or 100)
        ram=float(n.get("ram_pct",100) or 100)
        disk=float(n.get("disk_free",0) or 0)/(1024**3)
        if cpu>=settings.resource_cpu_limit or ram>=settings.resource_ram_limit or disk<settings.resource_disk_free_gb:
            continue
        candidates.append((cpu+ram,nid))
    return min(candidates)[1] if candidates else None

async def handle_command(db,session,chat_id,text,nodes):
    parts=text.strip().split()
    cmd=parts[0].lower() if parts else ""
    if cmd not in _READ_ONLY_OPERATIONS:
        await tg_send(session,chat_id,"NOT_IMPLEMENTED: authenticated ControlAPI command routing is required.")
        return
    now=time.time()
    if cmd=="/menu" or (cmd=="/start" and len(parts)==1):
        phase=await get_phase(db.pool)
        await tg_send(session,chat_id,f"Bybit Research Grid\nPhase: {phase['phase']}",_main_keyboard())
    elif cmd=="/ops":
        await tg_send(session,chat_id,"⚙ Управление системой",_ops_keyboard())
    elif cmd=="/sim":
        await tg_send(session,chat_id,"📈 Симулятивная торговля",_sim_keyboard())
    elif cmd=="/science":
        await tg_send(session,chat_id,"🔬 Научный модуль",_science_keyboard())
    elif cmd=="/phase":
        p=await get_phase(db.pool);caps=phase_capabilities(p["phase"])
        await tg_send(session,chat_id,
            "Lifecycle: "+p["phase"]+"\nCompleted: "+(", ".join(p["completed"]) or "-")+
            "\nCapabilities: "+", ".join(f"{k}={'ON' if v else 'OFF'}" for k,v in caps.items()))
    elif cmd=="/simstatus":
        rows=await db.pool.fetch("""SELECT status,count(*) n FROM scientific_simulation_runs GROUP BY status""")
        recent=await db.pool.fetchrow("""SELECT r.status,r.reason,r.completed_at,h.pattern,h.horizon_ms
          FROM scientific_simulation_runs r JOIN scientific_hypotheses h ON h.id=r.hypothesis_id
          ORDER BY r.created_at DESC LIMIT 1""")
        lines=["📈 Simulation gate"]+[f"{x['status']}: {x['n']}" for x in rows]
        if recent: lines.append(f"Last: {recent['status']} {recent['pattern']} h={recent['horizon_ms']}ms")
        await tg_send(session,chat_id,"\n".join(lines),_sim_keyboard())
    elif cmd=="/simruns":
        rows=await db.pool.fetch("""SELECT r.status,h.pattern,h.horizon_ms,r.metrics,r.reason
          FROM scientific_simulation_runs r JOIN scientific_hypotheses h ON h.id=r.hypothesis_id
          ORDER BY r.created_at DESC LIMIT 10""")
        lines=["Последние simulation runs:"]
        for x in rows:
            m=x["metrics"] or {}
            lines.append(f"{x['status']} | {x['pattern']} | h={x['horizon_ms']} | n={m.get('trades','-')} exp={m.get('expectancy_bps','-')} PF={m.get('profit_factor','-')}")
        await tg_send(session,chat_id,"\n".join(lines) if rows else "Simulation runs пока нет.",_sim_keyboard())
    elif cmd=="/simpassed":
        rows=await db.pool.fetch("""SELECT h.pattern,h.horizon_ms,r.metrics FROM scientific_simulation_runs r
          JOIN scientific_hypotheses h ON h.id=r.hypothesis_id
          WHERE r.status='SIMULATION_PASSED' ORDER BY r.completed_at DESC LIMIT 10""")
        lines=["✅ Simulation passed:"]
        for x in rows:
            m=x["metrics"] or {};lines.append(f"{x['pattern']} h={x['horizon_ms']} n={m.get('trades','-')} exp={m.get('expectancy_bps','-')}")
        await tg_send(session,chat_id,"\n".join(lines) if rows else "Нет SIMULATION_PASSED.",_sim_keyboard())
    elif cmd=="/simwaiting":
        rows=await db.pool.fetch("""SELECT h.pattern,h.horizon_ms,r.reason FROM scientific_simulation_runs r
          JOIN scientific_hypotheses h ON h.id=r.hypothesis_id
          WHERE r.status='WAITING_OOS' ORDER BY r.created_at DESC LIMIT 10""")
        lines=["⏳ Waiting OOS:"]
        lines += [f"{x['pattern']} h={x['horizon_ms']}: {x['reason']}" for x in rows]
        await tg_send(session,chat_id,"\n".join(lines) if rows else "Нет WAITING_OOS.",_sim_keyboard())
    elif cmd=="/sciencestatus":
        counts=await db.pool.fetch("""SELECT status,count(*) n FROM scientific_hypotheses GROUP BY status""")
        pending=await db.pool.fetchval("SELECT count(*) FROM scientific_outcome_requests WHERE status='PENDING'")
        bundles=await db.pool.fetchval("SELECT count(*) FROM historical_scientific_bundles")
        lines=["🔬 Scientific status",f"Historical bundles: {int(bundles or 0)}",f"Pending outcomes: {int(pending or 0)}"]
        lines += [f"{x['status']}: {x['n']}" for x in counts]
        await tg_send(session,chat_id,"\n".join(lines),_science_keyboard())
    elif cmd=="/discoveries":
        rows=await db.pool.fetch("""SELECT pattern,horizon_ms,status,updated_at FROM scientific_hypotheses
          WHERE status IN ('OBSERVED','REPLICATED','VALIDATED') ORDER BY updated_at DESC LIMIT 12""")
        lines=["💡 Научные открытия/кандидаты:"]
        lines += [f"{x['status']} | {x['pattern']} | h={x['horizon_ms']}ms" for x in rows]
        await tg_send(session,chat_id,"\n".join(lines) if rows else "Пока устойчивых открытий нет.",_science_keyboard())
    elif cmd=="/sciencehistory":
        rows=await db.pool.fetch("""SELECT source,sha256,research_scope,imported_at,status FROM historical_scientific_bundles
          ORDER BY imported_at DESC LIMIT 5""")
        lines=["📚 Historical scientific bootstrap:"]
        lines += [f"{x['status']} {x['source']} {str(x['sha256'])[:10]}… {x['research_scope']}" for x in rows]
        await tg_send(session,chat_id,"\n".join(lines) if rows else "Historical science bundle ещё не импортирован.",_science_keyboard())
    elif cmd=="/sciencemining":
        row=await db.pool.fetchrow("""SELECT split_key,candidate_count,accepted_count,status,completed_at
          FROM scientific_mining_runs ORDER BY started_at DESC LIMIT 1""")
        fam=await db.pool.fetchval("SELECT COALESCE(sum(hypotheses_tested),0) FROM scientific_mining_families")
        await tg_send(session,chat_id,
            f"⛏ Pattern mining\nTested: {int(fam or 0)}\nLast: {dict(row) if row else 'none'}",_science_keyboard())
    elif cmd=="/sciencerejected":
        rows=await db.pool.fetch("""SELECT h.pattern,h.horizon_ms,n.reason,n.updated_at FROM scientific_negative_memory n
          JOIN scientific_hypotheses h ON h.fingerprint=n.fingerprint ORDER BY n.updated_at DESC LIMIT 10""")
        lines=["❌ Отвергнутые закономерности:"]
        lines += [f"{x['pattern']} h={x['horizon_ms']}: {x['reason']}" for x in rows]
        await tg_send(session,chat_id,"\n".join(lines) if rows else "Negative memory пуста.",_science_keyboard())
    elif cmd=="/system":
        s=await runtime_state(db.pool)
        online=sum(1 for n in nodes.values() if now-float(n.get("last_seen",0))<settings.heartbeat_seconds*3)
        await tg_send(session,chat_id,f"SYSTEM: {s['state']}\nNodes: {len(nodes)}, online: {online}\nMarket data: {'ENABLED' if s['state']=='ACTIVE' else 'LOCKED'}\nReason: {s.get('reason') or '-'}")
    elif cmd in ("/joinpilot","/joinagent"):
        mode="PILOT" if cmd=="/joinpilot" else "NORMAL"
        label=parts[1] if len(parts)>1 else f"telegram:{chat_id}"
        expires=datetime.now(timezone.utc)+timedelta(minutes=15)
        try:
            token=await create_enrollment_token(db.pool,label,expires,mode)
        except ValueError as e:
            await tg_send(session,chat_id,f"Enrollment rejected: {e}")
            return
        await tg_send(
            session,chat_id,
            f"{mode} enrollment token (one use, expires in 15 minutes):\n{token}\n"
            "Run the signed/hash-verified onboarding bundle as Administrator on the new Windows PC. "
            "The client does not choose its server-authorized role."
        )
    elif cmd=="/begin":
        s=await runtime_state(db.pool)
        if s["state"]=="ACTIVE":
            await tg_send(session,chat_id,"System is already ACTIVE.")
            return
        if s["state"]!="INFRA_ONLY":
            await tg_send(session,chat_id,f"START blocked: SYSTEM state is {s['state']}.")
            return
        readiness=await start_readiness(db.pool,nodes,settings.heartbeat_seconds)
        if not readiness["ready"]:
            await tg_send(session,chat_id,"START blocked by readiness gate: "+", ".join(readiness["missing"]))
            return
        code=secrets.token_hex(3).upper()
        _pending_confirms[(str(chat_id),code)]=("fleet_begin",None,time.time()+120)
        await tg_send(session,chat_id,"START readiness OK. This will enable Bybit discovery, market collection, archive/backfill, feature generation, simulations and learning for the whole Grid.\nConfirm within 120s: /confirm "+code)
    elif cmd in ("/fleetpause","/fleetstop"):
        r=await fleet_stop(db.pool,nodes,f"telegram:{chat_id}")
        await tg_send(session,chat_id,f"SYSTEM: STOPPING. Stop queued for {len(r.get('commands',[]))} agents; STOPPED will be reported only after all required ACKs. Control heartbeat remains online.",_main_keyboard())
    elif cmd=="/fleetresume":
        r=await fleet_resume(db.pool,nodes,f"telegram:{chat_id}")
        kept=r.get("preserved_stopped") or []
        msg=f"SYSTEM: RESUMING. Resume queued for {len(r.get('commands',[]))} agents; ACTIVE will open only after all required ACKs."
        if kept: msg+=" Previously stopped nodes preserved: "+", ".join(kept)
        await tg_send(session,chat_id,msg,_main_keyboard())
    elif cmd=="/fleetdelete":
        code=secrets.token_hex(3).upper()
        _pending_confirms[(str(chat_id),code)]=("fleet_delete",None,time.time()+120)
        await tg_send(session,chat_id,"DANGER: this will purge Grid software and Grid-owned data from ALL registered computers. CONTROL is deleted LAST, only after every agent acknowledges purge.\nConfirm within 120s: /confirm "+code)
    elif cmd=="/pilot":
        rows=await pilot_state(db.pool,parts[1] if len(parts)>1 else None)
        rows=[rows] if isinstance(rows,dict) else rows
        if not rows:
            await tg_send(session,chat_id,"No pilot bootstrap state.")
        else:
            lines=["Pilot bootstrap:"]
            for r in rows:
                lines.append(f"{r['node_id']}: {r['mode']} / {r['phase']}, progress={float(r['progress']):.1f}%, paused={r['paused']}")
                missing=(r.get("details") or {}).get("missing_readiness")
                if missing: lines.append("  waiting: "+", ".join(missing))
            await tg_send(session,chat_id,"\n".join(lines))
    elif cmd=="/pilotvalidate":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /pilotvalidate NODE"); return
        nid=parts[1]
        code=secrets.token_hex(3).upper()
        _pending_confirms[(str(chat_id),code)]=("pilot_validate",nid,time.time()+120)
        await tg_send(
            session,chat_id,
            f"Pilot validation requested for {nid}. This only changes the durable pilot lifecycle; "
            "the global runtime must remain STOPPED and no market workload is opened by this step.\n"
            f"Confirm within 120s: /confirm {code}"
        )
    elif cmd=="/health":
        h=await fleet_health(db.pool,nodes,settings.heartbeat_seconds)
        delivery=await notification_status(db.pool)
        leader=h["leader"]["owner"] if h["leader"] else "none"
        lines=[f"Grid health: leader={leader}",f"online={len(h['online'])} offline={len(h['offline'])}",
               f"Notifications: {delivery['state']}; pending={delivery['pending']}, in-flight={delivery['sending']}, uncertain={delivery['ambiguous']} (uncertain deliveries require review; no automatic retry)"]
        lines.append("integrity: "+(", ".join(h["integrity"]) if h["integrity"] else "OK"))
        lines.append("pressure: "+(", ".join(h["pressure"]) if h["pressure"] else "OK"))
        lines.append("DB queue/spool: "+(", ".join(h["queues"]) if h["queues"] else "OK"))
        if h["repairs"]:
            lines.append("repairs: "+", ".join(f"{x['node_id']}={x['status']}" for x in h["repairs"][:5]))
        ha=await ha_status(db.pool,nodes,settings.heartbeat_seconds)
        lines.append(f"HA: {ha['ha_level']}, candidates={ha['control_candidates']}, DB failover={'ON' if ha['automatic_db_failover'] else 'OFF'}")
        await tg_send(session,chat_id,"\n".join(lines))
    elif cmd=="/nodes":
        lines=["Grid nodes:"]+[_node_line(nid,n,now) for nid,n in sorted(nodes.items())]
        await tg_send(session,chat_id,"\n".join(lines) if len(lines)>1 else "No nodes registered.")
    elif cmd=="/node":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /node NODE"); return
        nid=parts[1]; n=nodes.get(nid)
        if not n:
            await tg_send(session,chat_id,f"Unknown node: {nid}"); return
        age=max(0,int(now-float(n.get("last_seen",0))))
        p=await pilot_state(db.pool,nid)
        mode=(p or {}).get("mode",n.get("live_mode","NORMAL"))
        syms=n.get("wanted_symbols",0); streams=n.get("active_trade_streams",0)
        assigned=n.get("assigned_symbols") or []
        lines=[f"Node {nid}",f"mode={mode} online={age<settings.heartbeat_seconds*3} seen={age}s",
               f"workload: wanted={syms} streams={streams} stopped={n.get('operator_stopped',False)}",
               f"resources: cpu={n.get('cpu_pct','?')}% ram={n.get('ram_pct','?')}% pressure={n.get('pressure_state','?')}",
               f"local data: {_pretty_bytes(n.get('grid_local_data_bytes'))} (agents are DB-less)",
               f"WAL: minute={_pretty_bytes(n.get('spool_bytes'))} micro={_pretty_bytes(n.get('micro_spool_bytes'))}",
               f"logs={_pretty_bytes(n.get('logs_bytes'))} ML={_pretty_bytes(n.get('ml_artifacts_bytes'))} strategies={_pretty_bytes(n.get('strategy_cache_bytes'))}",
               f"queues: minute={n.get('db_queue_ratio','?')} micro={n.get('micro_queue_ratio','?')}",
               f"integrity={n.get('integrity_ok','?')} assignments={len(assigned) if isinstance(assigned,list) else syms}"]
        await tg_send(session,chat_id,"\n".join(lines))
    elif cmd=="/status":
        if len(parts)==1:
            online=sum(1 for n in nodes.values() if now-float(n.get("last_seen",0))<settings.heartbeat_seconds*3)
            await tg_send(session,chat_id,f"Nodes: {len(nodes)}, online: {online}, offline: {len(nodes)-online}")
        else:
            nid=parts[1]
            n=nodes.get(nid)
            await tg_send(session,chat_id,_node_line(nid,n,now) if n else f"Unknown node: {nid}")
    elif cmd in ("/pause","/resume","/stop","/start","/restart","/rollback"):
        if cmd in ("/resume","/start"):
            gs=await runtime_state(db.pool)
            if gs["state"]!="ACTIVE":
                await tg_send(session,chat_id,f"Blocked: global SYSTEM state is {gs['state']}. Use ПРОДОЛЖИТЬ for the whole Grid first.")
                return
        if len(parts)!=2:
            await tg_send(session,chat_id,f"Usage: {cmd} NODE")
            return
        cid=await enqueue_command(db.pool,parts[1],cmd[1:],{})
        await tg_send(session,chat_id,f"{cmd[1:]} queued for {parts[1]} ({cid})")
    elif cmd=="/update":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /update VERSION")
            return
        version=parts[1]
        canary=_healthy_canary(nodes)
        if not canary:
            await tg_send(session,chat_id,"No healthy online node available for canary.")
            return
        try:
            rel=await start_canary(db.pool,version,canary,3)
        except ValueError as e:
            await tg_send(session,chat_id,f"Update rejected: {e}")
            return
        cid=await enqueue_command(db.pool,canary,"update",rel)
        await tg_send(session,chat_id,f"Canary update {version} queued for {canary} ({cid}). Waiting for 3 healthy heartbeats.")
    elif cmd=="/rollout":
        rows=await db.pool.fetch("""SELECT version,phase,status,canary_node,required_health_acks,last_error
                                  FROM rollout_state ORDER BY created_at DESC LIMIT 5""")
        if not rows:
            await tg_send(session,chat_id,"No rollout history.")
        else:
            lines=["Recent rollouts:"]
            for r in rows:
                lines.append(f"{r['version']}: {r['phase']} / {r['status']}, canary={r['canary_node']}, error={r['last_error'] or '-'}")
            await tg_send(session,chat_id,"\n".join(lines))
    elif cmd=="/errors":
        rows=await db.pool.fetch("""SELECT node_id,action,status,error,created_at FROM agent_commands
                                  WHERE status='failed' ORDER BY created_at DESC LIMIT 10""")
        lines=["Recent command errors:"]
        lines += [f"{r['node_id']} {r['action']}: {r['error'] or 'failed'}" for r in rows]
        await tg_send(session,chat_id,"\n".join(lines) if rows else "No recent command errors.")
    elif cmd=="/logs":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /logs NODE")
            return
        nid=parts[1]
        if nid not in nodes:
            await tg_send(session,chat_id,f"Unknown node: {nid}")
            return
        cid=await enqueue_command(db.pool,nid,"log_tail",{"lines":120})
        await tg_send(session,chat_id,f"Log tail requested from {nid} ({cid}). Use /logresult {cid} in a few seconds.")
    elif cmd=="/logresult":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /logresult COMMAND_ID")
            return
        try:
            row=await db.pool.fetchrow("""SELECT node_id,status,result,error FROM agent_commands
                WHERE id=$1::uuid AND action='log_tail'""",parts[1])
        except Exception:
            row=None
        if not row:
            await tg_send(session,chat_id,"Unknown log request.")
        elif row["status"]!="done":
            await tg_send(session,chat_id,f"{row['node_id']}: {row['status']} {row['error'] or ''}".strip())
        else:
            result=_decode_command_result(row["result"])
            lines=result.get("lines",[])
            body="\n".join(lines[-80:])
            await tg_send(session,chat_id,body or result.get("message","No log lines."))
    elif cmd=="/uninstall":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /uninstall NODE")
            return
        code=secrets.token_hex(3).upper()
        _pending_confirms[(str(chat_id),code)]=("uninstall",parts[1],time.time()+120)
        await tg_send(session,chat_id,f"Confirm uninstall of {parts[1]} within 120s: /confirm {code}")
    elif cmd=="/cleanupplan":
        lines=["Retention dry-run:"]
        for dataset,days in RETENTION_DEFAULTS.items():
            p=await cleanup_plan(db.pool,dataset,days)
            lines.append(f"{dataset}: deletable={p['deletable']} blocked={p.get('blocked') or '-'}")
        await tg_send(session,chat_id,"\n".join(lines))
    elif cmd=="/cleanup":
        code=secrets.token_hex(3).upper()
        _pending_confirms[(str(chat_id),code)]=("cleanup",None,time.time()+120)
        await tg_send(session,chat_id,f"Confirm DB cleanup within 120s: /confirm {code}")
    elif cmd=="/confirm":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /confirm CODE")
            return
        key=(str(chat_id),parts[1].upper())
        item=_pending_confirms.pop(key,None)
        if not item or item[2]<time.time():
            await tg_send(session,chat_id,"Confirmation expired or invalid.")
            return
        action,node_id,_=item
        if action=="uninstall":
            cid=await enqueue_command(db.pool,node_id,"uninstall",{"purge_data":False})
            await tg_send(session,chat_id,f"Uninstall queued for {node_id} ({cid}); data preserved.")
        elif action=="pilot_validate":
            try:
                state=await begin_server_pilot_validation(
                    db.pool,node_id,nodes,settings.heartbeat_seconds
                )
            except ValueError as e:
                await tg_send(session,chat_id,f"Pilot validation rejected: {e}")
                return
            await tg_send(
                session,chat_id,
                f"Pilot {node_id}: {state['mode']} / {state['phase']}, "
                f"progress={float(state['progress']):.1f}%, paused={state['paused']}. "
                "Global runtime remains STOPPED; use the separate fleet lifecycle only when ready."
            )
        elif action=="fleet_begin":
            current=await runtime_state(db.pool)
            if current["state"]!="INFRA_ONLY":
                await tg_send(session,chat_id,f"START confirmation rejected: SYSTEM state changed to {current['state']}.",_main_keyboard())
                return
            readiness=await start_readiness(db.pool,nodes,settings.heartbeat_seconds)
            if not readiness["ready"]:
                await tg_send(session,chat_id,"START confirmation rejected by readiness gate: "+", ".join(readiness["missing"]),_main_keyboard())
                return
            try:
                state=await resume_fleet(db.pool,nodes,f"telegram:{chat_id}",expected_state="INFRA_ONLY")
            except ValueError as exc:
                await tg_send(session,chat_id,f"START confirmation rejected: {exc}.",_main_keyboard())
                return
            await tg_send(session,chat_id,f"SYSTEM: {state['state']}. Market workloads require ACTIVE.",_main_keyboard())
        elif action=="fleet_delete":
            r=await begin_fleet_delete(db.pool,nodes,f"telegram:{chat_id}")
            await tg_send(session,chat_id,f"DELETE operation {r['operation_id']} started for {len(r['targets'])} agents. CONTROL remains online until all agents acknowledge purge. Check: /deletestatus {r['operation_id']}")
        else:
            result=await cleanup_all(db.pool)
            await tg_send(session,chat_id,"Cleanup completed: "+", ".join(f"{k}={v}" for k,v in result.items()))
    elif cmd=="/deletestatus":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /deletestatus OPERATION_ID"); return
        r=await fleet_delete_status(db.pool,parts[1])
        if not r: await tg_send(session,chat_id,"Unknown delete operation.")
        elif r["status"]=="READY_CONTROL_PURGE":
            await tg_send(session,chat_id,"All agent purge commands acknowledged. CONTROL is ready for final local purge.")
        else:
            await tg_send(session,chat_id,"DELETE waiting. Pending: "+(", ".join(r["pending"]) or "-")+"; failed: "+(", ".join(r["failed"]) or "-"))
    elif cmd=="/controlupdate":
        if len(parts)!=2:
            await tg_send(session,chat_id,"Usage: /controlupdate VERSION"); return
        rel=await db.pool.fetchrow("""SELECT r.version,r.package_url,r.sha256,s.status AS rollout_status
          FROM agent_releases r JOIN rollout_state s ON s.version=r.version
          WHERE r.version=$1 AND r.channel='stable' AND r.enabled=true""",parts[1])
        if not rel or rel["rollout_status"]!="complete":
            await tg_send(session,chat_id,"CONTROL update rejected: promoted worker rollout is not complete."); return
        data_root=pathlib.Path(os.environ.get("ProgramData",r"C:\\ProgramData"))/"BybitClusterGrid"
        install_root=pathlib.Path(os.environ.get("ProgramFiles",r"C:\\Program Files"))/"BybitClusterGrid"
        pending=install_root/"pending.version"
        if (data_root/"control-update.lock").exists() or (pending.exists() and pending.read_text(encoding="utf-8-sig").strip()):
            await tg_send(session,chat_id,"CONTROL update or release health verification already running."); return
        python=data_root/"runtime"/"venv"/"Scripts"/"python.exe"
        log_path=data_root/"logs"/"control-self-update.log";log_path.parent.mkdir(parents=True,exist_ok=True)
        out=open(log_path,"ab",buffering=0)
        try:
            subprocess.Popen([str(python),"-m","grid.control_self_update",
                "--version",str(rel["version"]),"--url",str(rel["package_url"]),"--sha256",str(rel["sha256"])],
                cwd=str(pathlib.Path(__file__).resolve().parents[1]),stdout=out,stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),close_fds=True)
        finally: out.close()
        await tg_send(session,chat_id,f"CONTROL update {rel['version']} started. The bot may be offline briefly; use /controlupdatestatus after restart.")
    elif cmd=="/controlupdatestatus":
        data_root=pathlib.Path(os.environ.get("ProgramData",r"C:\\ProgramData"))/"BybitClusterGrid"
        install_root=pathlib.Path(os.environ.get("ProgramFiles",r"C:\\Program Files"))/"BybitClusterGrid"
        try: st=json.loads((data_root/"control-update-status.json").read_text(encoding="utf-8"))
        except Exception: st={}
        def marker(name):
            try:return (install_root/name).read_text(encoding="utf-8-sig").strip()
            except OSError:return "-"
        current=marker("current.version");previous=marker("previous.version");pending=marker("pending.version")
        state=str(st.get("state","idle"));version=str(st.get("version","-"))
        if state=="staged" and version!="-":
            if current==version and pending=="-": state="healthy"
            elif current!=version and pending=="-": state="rolled_back"
        await tg_send(session,chat_id,
            f"CONTROL update: {state}\nVersion: {version}\nCurrent: {current}\nPrevious: {previous}\nPending: {pending}")
    elif cmd in ("/db","/dbsize","/storage"):
        st=await database_stats(db.pool)
        lines=[f"DB: {st['database']['name']}","Size: "+str(st["database"]["pretty"]),"Largest tables:"]
        lines += [f"- {t['table_name']}: {t['pretty']}" for t in st["tables"][:8]]
        await tg_send(session,chat_id,"\n".join(lines))
    else:
        await tg_send(session,chat_id,"Commands: /menu /system /joinpilot [LABEL] /joinagent [LABEL] /begin /fleetstop /fleetresume /fleetdelete /pilot /pilot [NODE] /pilotvalidate NODE /health /nodes /node NODE /status [NODE] /update VERSION /rollout /errors /logs NODE /logresult ID /pause NODE /resume NODE /stop NODE /start NODE /restart NODE /rollback NODE /uninstall NODE /cleanupplan /cleanup /db /controlupdate VERSION /controlupdatestatus")

async def _maybe_finalize_fleet_delete(db,session):
    op=await latest_operation(db.pool,"DELETE")
    if not op or op["status"] not in ("WAITING","READY_CONTROL_PURGE"):
        return
    status=await fleet_delete_status(db.pool,str(op["id"]))
    if not status or status["status"]!="READY_CONTROL_PURGE":
        return
    # Mark durably BEFORE spawning the final remover so a Telegram-loop retry cannot
    # launch multiple destructive processes.
    changed=await db.pool.execute("""UPDATE fleet_operations SET status='CONTROL_PURGE_STARTED',
      completed_at=now() WHERE id=$1 AND status='READY_CONTROL_PURGE'""",op["id"])
    if not str(changed).endswith("1"):
        return
    chats=[x.strip() for x in settings.telegram_allowed_chat_ids.split(",") if x.strip()]
    for chat_id in chats:
        try:
            await tg_send(session,chat_id,"All agents acknowledged deletion. CONTROL and Grid-owned PostgreSQL/data are now being removed. This bot will go offline when deletion completes.")
        except Exception as exc:
            log.warning("telegram purge notification failed",extra={"event":"telegram_purge_notify_failed","component":type(exc).__name__[:80]})
    data_root=pathlib.Path(os.environ.get("ProgramData",r"C:\\ProgramData"))/"BybitClusterGrid"
    script=data_root/"installer"/"uninstall.ps1"
    if not script.exists():
        await db.pool.execute("UPDATE fleet_operations SET status='FAILED',details=details || $2::jsonb WHERE id=$1",
                              op["id"],'{"control_error":"local uninstall script missing"}')
        return
    subprocess.Popen(["powershell.exe","-NoProfile","-ExecutionPolicy","Bypass","-File",str(script),"-PurgeData"],
                     creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))

async def _notify_expansion_ready(db,session):
    rows=await expansion_ready(db.pool)
    chats=[x.strip() for x in settings.telegram_allowed_chat_ids.split(",") if x.strip()]
    if not chats:return
    for r in rows:
        if r.get("expansion_notified_at") is not None: continue
        message=f"Pilot {r['node_id']} completed bootstrap and live validation. Grid is READY_FOR_EXPANSION; other agents may now be installed."
        sent=False
        for chat_id in chats:
            try:
                await tg_send(session,chat_id,message); sent=True
            except Exception as exc:
                log.warning("pilot readiness notification failed",extra={"event":"pilot_notify_failed","component":type(exc).__name__[:80]})
        if sent: await mark_expansion_notified(db.pool,r["node_id"])

async def telegram_loop(db,nodes):
    if not settings.telegram_bot_token:
        log.info("telegram disabled",extra={"event":"telegram_disabled"})
        return
    if not settings.telegram_allowed_chat_ids.strip():
        log.error("telegram disabled: allowlist is empty",extra={"event":"telegram_no_allowlist"})
        return
    offset=await telegram_cursor(db.pool)
    node_id=getattr(db,'node_id','telegram-leader')
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as session:
        try:
            me=await _tg_api(session,"getMe",retries=1)
            log.info("telegram authenticated",extra={"event":"telegram_authenticated",
                     "component":str((me.get("result") or {}).get("username") or "bot")})
        except Exception as exc:
            log.error("telegram disabled: bot authentication failed",extra={"event":"telegram_auth_failed","component":type(exc).__name__[:80]})
            return
        while True:
            try:
                data=await _tg_api(session,"getUpdates",params={"timeout":30,"offset":offset})
                for upd in data.get("result",[]):
                    next_offset=max(offset,upd["update_id"]+1)
                    cb=upd.get("callback_query") or {}
                    msg=upd.get("message") or cb.get("message") or {}
                    chat=(msg.get("chat") or {}).get("id")
                    txt=msg.get("text","")
                    if cb:
                        mapping={
                          "fleet:begin":"/begin","fleet:stop":"/fleetstop","fleet:resume":"/fleetresume",
                          "fleet:delete":"/fleetdelete","fleet:nodes":"/nodes","fleet:system":"/system",
                          "fleet:menu":"/menu","menu:ops":"/ops","menu:sim":"/sim","menu:science":"/science",
                          "menu:health":"/health","sim:status":"/simstatus","sim:runs":"/simruns",
                          "sim:passed":"/simpassed","sim:waiting":"/simwaiting",
                          "science:status":"/sciencestatus","science:discoveries":"/discoveries",
                          "science:mining":"/sciencemining","science:history":"/sciencehistory",
                          "science:rejected":"/sciencerejected","science:phase":"/phase"
                        }
                        data=cb.get("data") or ""
                        txt=mapping.get(data,"")
                        if data.startswith("node:"):
                            p=data.split(":",2)
                            if len(p)==3:
                                action,nid=p[1],p[2]
                                cmdmap={"show":"/node","pause":"/pause","resume":"/resume","stop":"/stop","start":"/start","restart":"/restart","logs":"/logs","uninstall":"/uninstall"}
                                if action in cmdmap: txt=cmdmap[action]+" "+nid
                        try:
                            await session.post(f"https://api.telegram.org/bot{settings.telegram_bot_token}/answerCallbackQuery",json={"callback_query_id":cb.get("id")})
                        except Exception as exc:
                            log.warning("telegram callback acknowledgement failed",extra={"event":"telegram_callback_ack_failed","component":type(exc).__name__[:80]})
                    if not cb and not txt.startswith("/"):
                        offset=await commit_telegram_cursor(db.pool,node_id,next_offset); continue
                    sender=cb.get("from") if cb else msg.get("from")
                    sender=sender if isinstance(sender,dict) else {}
                    operation=txt.split()[0].lower() if txt else "UNKNOWN"
                    callback_id=cb.get("id") if cb else None
                    authorized=(sender.get("is_bot") is False and allowed(chat,sender.get("id"),operation)
                                and (not cb or isinstance(callback_id,str) and 1<=len(callback_id)<=256))
                    admission=await admit_update(db.pool,upd["update_id"],chat,sender.get("id"),operation,
                                                 node_id,callback_id=callback_id,authorized=authorized)
                    if admission.decision in ("STUCK","CAPACITY"):
                        log.error("telegram admission blocked; cursor held",
                                  extra={"event":"telegram_admission_blocked","component":admission.decision})
                        raise RuntimeError("Telegram admission blocked; cursor held")
                    if admission.decision!="ACCEPTED":
                        offset=await commit_telegram_cursor(db.pool,node_id,next_offset); continue
                    try:
                        await handle_command(db,session,chat,txt,nodes)
                    except Exception:
                        await finish_update(db.pool,upd["update_id"],admission.receipt,failed=True)
                        raise RuntimeError("Telegram command failed") from None
                    if not await finish_update(db.pool,upd["update_id"],admission.receipt):
                        raise RuntimeError("Telegram completion rejected; cursor held")
                    offset=await commit_telegram_cursor(db.pool,node_id,next_offset)
                async def send_health(chat_id,text):
                    # Notification retries require an explicit delivery decision;
                    # this transport performs one HTTP attempt only.
                    await _tg_api(session,"sendMessage",body={"chat_id":chat_id,"text":text},retries=0)
                await notify_node_health(db.pool,nodes,settings.heartbeat_seconds,
                                         settings.grid_control_node_id,send_health,allowed)
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError,aiohttp.ClientError) as e:
                # Telegram getUpdates is a long-poll request. Network/idle timeouts are
                # expected transient transport events; preserve the cursor and retry without
                # turning routine connectivity jitter into an application ERROR.
                log.warning("telegram transport retry",extra={
                    "event":"telegram_transport_retry",
                    "component":type(e).__name__,
                })
                await asyncio.sleep(2)
            except Exception as exc:
                log.error("telegram loop failed",extra={"event":"telegram_error","component":type(exc).__name__[:80]})
                await asyncio.sleep(5)
