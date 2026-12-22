import math
import unittest
from math_backtest.research.structural_state_graph import StructuralStateGraph

class GraphRegression(unittest.TestCase):
    def test_refused_sync_observation_leaves_no_state_or_edge(self):
        g=StructuralStateGraph()
        g.observe('A',regime='normal')
        before=g.forecast('A')
        with self.assertRaises(ValueError):
            g.observe('B',regime='normal',utility=float('nan'))
        self.assertEqual(g.node('B').visits,0)
        self.assertEqual(g.forecast('A'),before)
        g.observe('C',regime='normal')
        self.assertEqual(g.forecast('A').ranked,(('C',1.0,1),))
    def test_mean_of_finite_utilities_is_finite(self):
        g=StructuralStateGraph()
        g.observe('A',regime='normal',utility=1e308)
        g.observe('A',regime='normal',utility=1e308)
        self.assertEqual(g.node('A').mean_utility,1e308)
    def test_finite_large_prior_keeps_probability_normalization(self):
        g=StructuralStateGraph(prior_strength=1e308)
        for s in ('A','B','A','C'):
            g.observe(s,regime='normal')
        self.assertAlmostEqual(sum(p for _,p,_ in g.forecast('A').ranked),1.0)
    def test_ordinary_transition_and_utility(self):
        g=StructuralStateGraph()
        for s,v in [('A',1.),('B',2.),('A',3.),('C',4.)]:
            g.observe(s,regime='normal',utility=v)
        self.assertEqual(g.node('A').mean_utility,2.)
        self.assertEqual(g.forecast('A').ranked,(('B',.5,1),('C',.5,1)))

if __name__ == '__main__': unittest.main()
