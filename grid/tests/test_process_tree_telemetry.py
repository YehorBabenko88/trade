from types import SimpleNamespace
from unittest.mock import patch
from grid import resources


def test_process_tree_cpu_is_measured_across_samples_and_normalized():
    class Process:
        def __init__(self,pid,rss):self.pid=pid;self.rss=rss;self.seconds=1
        def create_time(self):return 100
        def cpu_times(self):return SimpleNamespace(user=self.seconds,system=0)
        def memory_info(self):return SimpleNamespace(rss=self.rss)
        def children(self,recursive=True):return [child]
    parent=Process(1,10);child=Process(2,20)
    resources._PROCESS_SAMPLES.clear()
    try:
        with patch.object(resources.time,'monotonic',side_effect=[10,12]),patch.object(resources.psutil,'cpu_count',return_value=4):
            first=resources.process_tree_usage(parent)
            assert first['system_process_cpu_pct'] is None
            parent.seconds=3;child.seconds=3
            second=resources.process_tree_usage(parent)
            assert second=={'system_process_rss':30,'system_process_count':2,'system_process_cpu_pct':50}
    finally:resources._PROCESS_SAMPLES.clear()
