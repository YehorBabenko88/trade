"""Read-only Grid fleet telemetry; no local machine probing or database writes."""
from datetime import datetime, timezone
from . import data

def _from_cluster(view):
    d=view["data"]
    nodes=[dict(node_id=n.get("node_id"),hostname=n.get("hostname"),online=bool(n.get("online")),
                age_seconds=n.get("age_seconds"),last_seen=None,cpu_pct=n.get("cpu_pct"),
                ram_pct=n.get("ram_pct"),disk_free_bytes=n.get("disk_free"),
                assigned_symbols=int(n.get("assigned_symbols") or 0),cpu_count=n.get("cpu_count"),
                ram_total_bytes=n.get("ram_total"),capacity_share=n.get("capacity_share"),
                math_ready=n.get("math_ready"),role=n.get("node_role"),
                uptime_s=n.get("uptime_s"),host_uptime_s=n.get("host_uptime_s"),
                process_rss=n.get("process_rss"),process_cpu_pct=n.get("process_cpu_pct"),
                system_process_rss=n.get("system_process_rss"),
                system_process_cpu_pct=n.get("system_process_cpu_pct"),
                system_process_count=n.get("system_process_count"),
                local_data_bytes=n.get("grid_local_data_bytes"),
                pressure_state=n.get("pressure_state"),platform=n.get("platform"),
                agent_version=n.get("agent_version"))
           for n in d["nodes"]]
    queues=d.get("queues") or {}
    size=queues.get("database_bytes")
    return dict(source='grid:/cluster/summary',runtime_state=d.get("runtime_state"),nodes=nodes,online=d["nodes_online"],total=d["nodes_total"],
                totals={k:d.get(k) for k in ("cpu_count","cpu_pct","ram_total_bytes","ram_used_bytes","ram_pct",
                                             "disk_total_bytes","disk_free_bytes","local_data_bytes",
                                             "assigned_symbols","instrument_count")},
                queues={k:v for k,v in queues.items() if k!="database_bytes"} or None,
                database_sizes=dict(state='OK',database_bytes=size) if size is not None else dict(state='NOT_EXPOSED_BY_SOURCE'),
                auxiliary_services=dict(state='NOT_EXPOSED_BY_SOURCE'))

def fleet_snapshot():
    """Prefer the coordinator's whole-cluster summary; else the node list of
    Grid's read API (older Grid without ``/cluster/summary``)."""
    from . import system
    try:
        view=system.cluster()
    except system.NotFound:
        view=None
    if view and view.get("state")=="OK":
        return _from_cluster(view)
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
