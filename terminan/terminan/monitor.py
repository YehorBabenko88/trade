"""Read-only Grid fleet telemetry; no local machine probing or database writes."""
from datetime import datetime, timezone
from . import data

def fleet_snapshot():
    rows=data.nodes()
    now=datetime.now(timezone.utc)
    nodes=[]
    for row in rows:
        node_id,hostname,cpu,ram,disk,symbols=(row.get(k) for k in ("node_id","hostname","cpu_pct","ram_pct","disk_free_bytes","assigned_symbols"))
        try:
            last_seen=datetime.fromisoformat(row["last_seen"]) if row.get("last_seen") else None
        except (TypeError,ValueError):
            last_seen=None
        if last_seen is not None and last_seen.tzinfo is None:
            last_seen=last_seen.replace(tzinfo=timezone.utc)
        age=max(0,(now-last_seen).total_seconds()) if last_seen else None
        nodes.append(dict(node_id=node_id,hostname=hostname,last_seen=last_seen.isoformat() if last_seen else None,age_seconds=round(age,1) if age is not None else None,online=age is not None and age<=120,cpu_pct=float(cpu) if cpu is not None else None,ram_pct=float(ram) if ram is not None else None,disk_free_bytes=int(disk) if disk is not None else None,assigned_symbols=int(symbols or 0)))
    return dict(source='grid./market/v1/nodes',nodes=nodes,online=sum(n['online'] for n in nodes),total=len(nodes),database_sizes=dict(state='NOT_EXPOSED_BY_SOURCE'),auxiliary_services=dict(state='NOT_EXPOSED_BY_SOURCE'))
