"""Versioned admission policy; does not kill work already holding a lease."""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT={'enabled':False,'timezone':'UTC','start':'18:00','stop':'05:00','cpu_limit':50,'ram_limit':75}
KEY='runtime_policy'

def validate(value):
    if type(value) is not dict or set(value)!=set(DEFAULT):raise ValueError('invalid policy fields')
    if type(value['enabled']) is not bool:raise ValueError('enabled must be boolean')
    if type(value['timezone']) is not str or len(value['timezone'])>100:raise ValueError('invalid timezone')
    try:ZoneInfo(value['timezone'])
    except (ZoneInfoNotFoundError,ValueError):raise ValueError('unknown timezone') from None
    for key in ('start','stop'):
        text=value[key]
        if type(text) is not str or len(text)!=5 or text[2]!=':' or not (text[:2]+text[3:]).isascii() or not (text[:2]+text[3:]).isdigit():raise ValueError('use HH:MM')
        if int(text[:2])>23 or int(text[3:])>59:raise ValueError('invalid clock')
    for key in ('cpu_limit','ram_limit'):
        if type(value[key]) is not int or not 1<=value[key]<=95:raise ValueError('limits must be integers 1..95')
    return dict(value)

def allows(policy,now=None):
    if not policy['enabled']:return True
    local=(now or datetime.now(timezone.utc)).astimezone(ZoneInfo(policy['timezone']))
    clock=local.strftime('%H:%M');start=policy['start'];stop=policy['stop']
    return start<=clock<stop if start<stop else (clock>=start or clock<stop) if start>stop else False

async def read(pool):
    row=await pool.fetchrow('SELECT value,version FROM replicated_control_state WHERE state_key=$1',KEY)
    if not row:return {'version':0,'policy':dict(DEFAULT)}
    value=row['value'];value=json.loads(value) if isinstance(value,str) else value
    return {'version':int(row['version']),'policy':validate(value)}

async def save(pool,value,expected_version,node_id):
    policy=validate(value)
    if type(expected_version) is not int or not 0<=expected_version<2**63:raise ValueError('invalid revision')
    row=await pool.fetchrow('''INSERT INTO replicated_control_state(state_key,value,updated_by)
      SELECT $1,$2::jsonb,$3 WHERE $4::bigint=0
      ON CONFLICT(state_key) DO UPDATE SET value=$2::jsonb,version=replicated_control_state.version+1,
      updated_by=$3,updated_at=now() WHERE replicated_control_state.version=$4
      RETURNING version''',KEY,json.dumps(policy),node_id,expected_version) if expected_version==0 else await pool.fetchrow('''
      UPDATE replicated_control_state SET value=$2::jsonb,version=version+1,updated_by=$3,updated_at=now()
      WHERE state_key=$1 AND version=$4 RETURNING version''',KEY,json.dumps(policy),node_id,expected_version)
    if not row:raise RuntimeError('policy revision conflict')
    return {'version':int(row['version']),'policy':policy}
