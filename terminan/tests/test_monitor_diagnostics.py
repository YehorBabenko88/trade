import unittest
from terminan.monitor import _from_cluster


class DiagnosticsTests(unittest.TestCase):
    def test_optional_telemetry_survives_projection_without_invented_values(self):
        node={'node_id':'pc1','online':True,'uptime_s':120,'system_process_rss':1024,
              'system_process_cpu_pct':2.5,'system_process_count':3,'host_uptime_s':500,
              'grid_local_data_bytes':4096}
        result=_from_cluster({'data':{'nodes':[node],'nodes_online':1,'nodes_total':1}})
        row=result['nodes'][0]
        self.assertEqual(row['uptime_s'],120)
        self.assertEqual(row['system_process_cpu_pct'],2.5)
        self.assertEqual(row['local_data_bytes'],4096)
        self.assertIsNone(row['process_rss'])
        self.assertEqual(result['database_sizes']['state'],'NOT_EXPOSED_BY_SOURCE')
