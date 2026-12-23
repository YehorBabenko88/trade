import json
import logging
import logging.handlers
import os
import sys
import time
from pathlib import Path


MAX_LOG_MESSAGE=16000
MAX_LOG_EXCEPTION=32000
_EXTRA_FIELDS=("node_id","symbol","event","attempt","delay","component","queue_depth",
               "queue_ratio","spool_ratio","disk_pressure_state","process_rss",
               "process_cpu_pct","lease_generation","job_id","version")

def _bounded(value,limit):
    text=str(value)
    return text if len(text)<=limit else text[:limit]+"...[truncated]"

class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "ts": time.time(),
            "level": record.levelname,
            "logger": record.name,
            "msg": _bounded(record.getMessage(),MAX_LOG_MESSAGE),
        }

        for k in _EXTRA_FIELDS:
            if hasattr(record, k):
                payload[k] = getattr(record, k)

        if record.exc_info:
            payload["exc"] = _bounded(self.formatException(record.exc_info),MAX_LOG_EXCEPTION)

        return json.dumps(payload, ensure_ascii=False)


def _log_dir():
    program_data = os.environ.get("ProgramData", r"C:\ProgramData")
    return Path(program_data) / "BybitClusterGrid" / "logs"


# Entry points (as launched by uni/scripts/cluster.py ROLE_COMMANDS) -> stable role.
_ENTRYPOINT_ROLES={
    "run_coordinator":"control",
    "coordinator":"control",
    "run_worker":"worker",
    "worker":"worker",
    "archive_service":"archive",
    "pilot_runner":"pilot",
    "legacy_bootstrap_import":"legacy-import",
}


def _safe_role(text):
    role="".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in str(text).strip().lower())
    return role.strip("-_")[:48]


def process_role(argv=None, env=None):
    """Stable, pid-independent name of this grid process.

    Every grid process on a PC used to share one ``grid.jsonl``; on Windows a
    rollover cannot rename a file another process holds open, so it grew
    without bound. ``GRID_LOG_ROLE`` overrides; otherwise the entry point
    (``run_coordinator.py``, ``run_worker.py``, ``-m grid.archive_service``)
    names the role.
    """
    env=os.environ if env is None else env
    explicit=_safe_role(env.get("GRID_LOG_ROLE",""))
    if explicit:
        return explicit
    argv=sys.argv if argv is None else argv
    entry=Path(str(argv[0])).stem if argv and argv[0] else ""
    if entry in _ENTRYPOINT_ROLES:
        return _ENTRYPOINT_ROLES[entry]
    return _safe_role(entry) or "grid"


def log_file_name(argv=None, env=None):
    return f"grid-{process_role(argv, env)}.jsonl"


def _same_log_file(handler, target_path):
    if not isinstance(handler, logging.FileHandler):
        return False

    try:
        current = Path(handler.baseFilename).resolve()
        target = Path(target_path).resolve()
        return current == target
    except Exception:
        return False


def setup_logging():
    level = getattr(
        logging,
        os.getenv("LOG_LEVEL", "INFO").upper(),
        logging.INFO,
    )

    root = logging.getLogger()
    root.setLevel(level)

    log_dir = _log_dir()
    log_dir.mkdir(parents=True, exist_ok=True)

    # One file per process role: a shared file never rotates on Windows.
    log_path = log_dir / log_file_name()
    formatter = JsonFormatter()

    # Uvicorn may already have installed console/root handlers.
    # Do not return early: ensure our JSON file handler exists.
    has_grid_file_handler = any(
        _same_log_file(handler, log_path)
        for handler in root.handlers
    )

    if not has_grid_file_handler:
        fh = logging.handlers.RotatingFileHandler(
            log_path,
            maxBytes=50_000_000,
            backupCount=10,
            encoding="utf-8",
        )
        fh.setLevel(level)
        fh.setFormatter(formatter)
        root.addHandler(fh)

    # Keep an application stdout handler only when root has none
    # other than our own file handler.
    has_stream_handler = any(
        isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
        for handler in root.handlers
    )

    if not has_stream_handler:
        sh = logging.StreamHandler(sys.stdout)
        sh.setLevel(level)
        sh.setFormatter(formatter)
        root.addHandler(sh)
