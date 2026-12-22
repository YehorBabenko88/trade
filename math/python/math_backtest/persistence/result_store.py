from __future__ import annotations
from pathlib import Path
import json,sqlite3,time,re


def _scientific_identity(identity, job_id, lease_token, node_generation):
    if identity is None:
        return None
    keys={'request_sha256','history_sha256','variant_id','result_sha256'}
    if type(identity) is not dict or set(identity)!=keys:
        raise ValueError('invalid scientific identity fields')
    for key in ('request_sha256','history_sha256','result_sha256'):
        if type(identity[key]) is not str or re.fullmatch(r'[0-9a-f]{64}',identity[key]) is None:
            raise ValueError('invalid scientific digest')
    variant=identity['variant_id']
    if type(variant) is not str or not variant.strip() or len(variant)>256:
        raise ValueError('invalid scientific variant')
    if type(job_id) is not str or not job_id.strip() or type(lease_token) is not int or lease_token<=0 or type(node_generation) is not int or node_generation<0:
        raise ValueError('scientific identity requires explicit job and fence')
    return json.dumps(identity,sort_keys=True,separators=(',',':'),allow_nan=False)


def _validate_bound_metrics(value):
    """Reject ambiguous non-finite/null metric values before staging bound results."""
    if value is None or (type(value) is str and value.strip().casefold() in
                         {'null', 'nan', 'infinity', '+infinity', '-infinity', 'inf', '+inf', '-inf'}):
        raise ValueError('invalid bound metric value')
    if type(value) is dict:
        for item in value.values():
            _validate_bound_metrics(item)
    elif type(value) in (list, tuple):
        for item in value:
            _validate_bound_metrics(item)


def _publication(row):
    return dict(zip(('run_id','symbol','strategy_id','strategy_version','created_at','metrics','job_id','lease_token','node_generation','scientific_identity'),
                    (*row[:5],json.loads(row[5]),*row[6:9],json.loads(row[9]))))

class ResultStore:
    def __init__(self,path,con): self.path=Path(path); self.con=con
    @classmethod
    def open(cls,path):
        p=Path(path); p.parent.mkdir(parents=True,exist_ok=True)
        con=sqlite3.connect(p,timeout=30)
        con.execute('PRAGMA journal_mode=WAL'); con.execute('PRAGMA busy_timeout=30000'); con.execute('PRAGMA synchronous=FULL'); con.execute('PRAGMA wal_autocheckpoint=1000')
        con.execute('''CREATE TABLE IF NOT EXISTS research_results(
            run_id TEXT NOT NULL,symbol TEXT NOT NULL,strategy_id TEXT NOT NULL,strategy_version TEXT NOT NULL,
            created_at REAL NOT NULL,metrics TEXT NOT NULL,
            PRIMARY KEY(run_id,symbol,strategy_id,strategy_version))''')
        cols={r[1] for r in con.execute('PRAGMA table_info(research_results)')}
        if 'job_id' not in cols: con.execute('ALTER TABLE research_results ADD COLUMN job_id TEXT')
        if 'lease_token' not in cols: con.execute('ALTER TABLE research_results ADD COLUMN lease_token INTEGER NOT NULL DEFAULT 0')
        if 'node_generation' not in cols: con.execute('ALTER TABLE research_results ADD COLUMN node_generation INTEGER NOT NULL DEFAULT 0')
        if 'scientific_identity' not in cols: con.execute('ALTER TABLE research_results ADD COLUMN scientific_identity TEXT')
        con.execute('CREATE INDEX IF NOT EXISTS ix_results_latest ON research_results(symbol,strategy_id,created_at DESC)')
        con.execute('''CREATE TABLE IF NOT EXISTS staged_research_results(
            stage_id TEXT PRIMARY KEY,run_id TEXT NOT NULL,symbol TEXT NOT NULL,strategy_id TEXT NOT NULL,
            strategy_version TEXT NOT NULL,created_at REAL NOT NULL,metrics TEXT NOT NULL,job_id TEXT,lease_token INTEGER NOT NULL DEFAULT 0,node_generation INTEGER NOT NULL DEFAULT 0)''')
        staged_cols={r[1] for r in con.execute('PRAGMA table_info(staged_research_results)')}
        if 'job_id' not in staged_cols:con.execute('ALTER TABLE staged_research_results ADD COLUMN job_id TEXT')
        if 'lease_token' not in staged_cols:con.execute('ALTER TABLE staged_research_results ADD COLUMN lease_token INTEGER NOT NULL DEFAULT 0')
        if 'node_generation' not in staged_cols:con.execute('ALTER TABLE staged_research_results ADD COLUMN node_generation INTEGER NOT NULL DEFAULT 0')
        if 'scientific_identity' not in staged_cols: con.execute('ALTER TABLE staged_research_results ADD COLUMN scientific_identity TEXT')
        con.commit(); return cls(p,con)
    def put(self,run_id,symbol,strategy_id,strategy_version,metrics,created_at=None):
        created_at=time.time() if created_at is None else float(created_at)
        with self.con:
            cursor=self.con.execute('''INSERT INTO research_results
                (run_id,symbol,strategy_id,strategy_version,created_at,metrics,job_id,lease_token,node_generation)
                VALUES(?,?,?,?,?,?,NULL,0,0)
                ON CONFLICT(run_id,symbol,strategy_id,strategy_version) DO UPDATE SET
                    created_at=excluded.created_at,metrics=excluded.metrics
                WHERE research_results.job_id IS NULL''',
                (run_id,symbol,strategy_id,strategy_version,created_at,json.dumps(metrics,sort_keys=True)))
            if cursor.rowcount!=1:
                raise ValueError('legacy write cannot replace a fenced result')
    def stage(self,stage_id,run_id,symbol,strategy_id,strategy_version,metrics,created_at=None,job_id=None,lease_token=0,node_generation=0,*,scientific_identity=None):
        created_at=time.time() if created_at is None else float(created_at)
        identity=_scientific_identity(scientific_identity,job_id,lease_token,node_generation)
        if identity is not None:
            _validate_bound_metrics(metrics)
        values=(run_id,symbol,strategy_id,strategy_version,created_at,json.dumps(metrics,sort_keys=True,allow_nan=identity is None),job_id,int(lease_token),int(node_generation),identity)
        with self.con:
            cursor=self.con.execute('''INSERT INTO staged_research_results
                (stage_id,run_id,symbol,strategy_id,strategy_version,created_at,metrics,job_id,lease_token,node_generation,scientific_identity)
                VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(stage_id) DO NOTHING''',(stage_id,*values))
            if cursor.rowcount==0:
                existing=self.con.execute('SELECT run_id,symbol,strategy_id,strategy_version,created_at,metrics,job_id,lease_token,node_generation,scientific_identity FROM staged_research_results WHERE stage_id=?',(stage_id,)).fetchone()
                if existing[:4]+existing[5:]!=values[:4]+values[5:]:
                    raise ValueError('conflicting stage identity or payload')

    def promote(self,stage_id,lease_validator,*,scientific_validator=None,_recovery_validator=None):
        """Publish under the existing lease and, for bound rows, exact scientific validation."""
        with self.con:
            if not self.con.in_transaction:
                self.con.execute('BEGIN IMMEDIATE')
            row=self.con.execute('SELECT run_id,symbol,strategy_id,strategy_version,created_at,metrics,job_id,lease_token,node_generation,scientific_identity FROM staged_research_results WHERE stage_id=?',(stage_id,)).fetchone()
            if row is None: return False
            if row[9] is not None and scientific_validator is None:
                raise ValueError('scientific publication validator required')
            valid=lease_validator() if _recovery_validator is None else _recovery_validator(row[6],int(row[7] or 0),int(row[8] or 0))
            if row[9] is not None:
                # A malformed/unavailable authority response is not a denial or a grant.
                # Raise inside the transaction so the stage survives for reconciliation.
                if type(valid) is not bool:
                    raise ValueError('lease validator must return an explicit bool')
                if valid:
                    valid=scientific_validator(_publication(row))
                    if type(valid) is not bool:
                        raise ValueError('scientific validator must return an explicit bool')
            if not valid:
                self.con.execute('DELETE FROM staged_research_results WHERE stage_id=?',(stage_id,))
                return False
            existing=self.con.execute('''SELECT job_id,lease_token,node_generation,metrics,scientific_identity,created_at FROM research_results
                WHERE run_id=? AND symbol=? AND strategy_id=? AND strategy_version=?''',row[:4]).fetchone()
            if existing is not None:
                job,token,generation,metrics,identity,published_at=existing
                if (job is not None and job!=row[6]) or int(token or 0)>int(row[7] or 0) or (identity is not None and (identity!=row[9] or metrics!=row[5])) or (job is not None and identity is None and row[9] is not None):
                    self.con.execute('DELETE FROM staged_research_results WHERE stage_id=?',(stage_id,))
                    return False
                if job is not None and int(token or 0)==int(row[7] or 0):
                    self.con.execute('DELETE FROM staged_research_results WHERE stage_id=?',(stage_id,))
                    return int(generation or 0)==int(row[8] or 0) and metrics==row[5]
                if identity is not None:
                    row=(*row[:4],published_at,*row[5:])
            self.con.execute('''INSERT OR REPLACE INTO research_results
                (run_id,symbol,strategy_id,strategy_version,created_at,metrics,job_id,lease_token,node_generation,scientific_identity)
                VALUES(?,?,?,?,?,?,?,?,?,?)''',row)
            self.con.execute('DELETE FROM staged_research_results WHERE stage_id=?',(stage_id,))
            return True

    def recover_staged(self,lease_validator,*,scientific_validator=None):
        """Revalidate the row actually locked by promotion, not a stale scan snapshot."""
        rows=self.con.execute('SELECT stage_id FROM staged_research_results ORDER BY stage_id').fetchall()
        promoted=discarded=0
        for (stage_id,) in rows:
            if self.promote(stage_id,None,scientific_validator=scientific_validator,_recovery_validator=lease_validator):promoted+=1
            else:discarded+=1
        return {'promoted':promoted,'discarded':discarded}

    def cleanup_staged(self,older_than,limit=1000):
        older_than=float(older_than);limit=int(limit)
        if limit<1:raise ValueError('cleanup limit must be positive')
        with self.con:
            ids=[r[0] for r in self.con.execute(
                'SELECT stage_id FROM staged_research_results WHERE created_at<? ORDER BY created_at LIMIT ?',
                (older_than,limit)).fetchall()]
            if ids:self.con.executemany('DELETE FROM staged_research_results WHERE stage_id=?',((x,) for x in ids))
        return len(ids)

    def discard_stage(self,stage_id):
        with self.con:
            self.con.execute('DELETE FROM staged_research_results WHERE stage_id=?',(stage_id,))

    def integrity_check(self):
        row=self.con.execute('PRAGMA quick_check').fetchone()
        return bool(row and str(row[0]).lower()=='ok')
    def latest_fenced(self,symbol,strategy_id,authority_validator,*,scientific_validator=None):
        rows=self.con.execute('''SELECT run_id,symbol,strategy_id,strategy_version,created_at,metrics,job_id,lease_token,node_generation,scientific_identity
            FROM research_results WHERE symbol=? AND strategy_id=? ORDER BY created_at DESC''',
            (symbol,strategy_id)).fetchall()
        for row in rows:
            # Legacy/unfenced rows are never silently trusted by distributed consumers.
            if row[6] is None:continue
            if row[9] is not None and (scientific_validator is None or scientific_validator(_publication(row)) is not True):continue
            if authority_validator(row[6],int(row[7] or 0),int(row[8] or 0)):
                if row[9] is not None:return _publication(row)
                return {'run_id':row[0],'symbol':row[1],'strategy_id':row[2],'strategy_version':row[3],
                        'created_at':row[4],'metrics':json.loads(row[5]),'job_id':row[6],
                        'lease_token':int(row[7] or 0),'node_generation':int(row[8] or 0)}
        return None

    def latest(self,symbol,strategy_id):
        row=self.con.execute('''SELECT run_id,symbol,strategy_id,strategy_version,created_at,metrics
            FROM research_results WHERE symbol=? AND strategy_id=? ORDER BY created_at DESC LIMIT 1''',
            (symbol,strategy_id)).fetchone()
        if row is None:return None
        return {'run_id':row[0],'symbol':row[1],'strategy_id':row[2],'strategy_version':row[3],
                'created_at':row[4],'metrics':json.loads(row[5])}
    def checkpoint_wal(self,mode='PASSIVE'):
        mode=str(mode).upper()
        if mode not in ('PASSIVE','FULL','RESTART','TRUNCATE'):
            raise ValueError('unsupported WAL checkpoint mode')
        return self.con.execute(f'PRAGMA wal_checkpoint({mode})').fetchone()
    def close(self):
        try: self.checkpoint_wal('PASSIVE')
        finally: self.con.close()
