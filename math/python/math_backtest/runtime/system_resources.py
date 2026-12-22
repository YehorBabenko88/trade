import os,shutil
from math_backtest.engine.resource_manager import ResourceSnapshot

def snapshot(path):
    # psutil is the optional ``backtest-worker`` extra; imported only when a
    # worker actually samples host resources, so the package imports without it.
    try:
        import psutil
    except ImportError as exc:
        raise RuntimeError('host resource snapshots require psutil (extra: backtest-worker)') from exc
    vm=psutil.virtual_memory(); disk=shutil.disk_usage(path)
    return ResourceSnapshot(
        vm.total,vm.available,disk.free,
        psutil.cpu_percent(interval=None),
        psutil.cpu_count(logical=True) or os.cpu_count() or 1)
