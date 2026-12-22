"""REVIEW-only distribution contract. Source metadata, not installed qualification."""
import os, pathlib, tomllib, unittest

ROOT = pathlib.Path(os.environ.get('GRID_PACKAGING_ROOT', pathlib.Path(__file__).resolve().parents[1]))

class PackagingContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.meta = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))

    def test_selected_math_distribution_only(self):
        deps = self.meta['project']['dependencies']
        self.assertEqual([x for x in deps if 'math' in x.lower()], ['math-sdk==0.1.2'])
        self.assertEqual(self.meta['project']['requires-python'], '>=3.13,<3.14')

    def test_exact_review_build_toolchain(self):
        self.assertEqual(self.meta['build-system']['requires'], ['setuptools==82.0.1', 'wheel==0.46.3'])
        self.assertEqual(self.meta['build-system']['build-backend'], 'setuptools.build_meta')

    def test_preserve_original_data_distribution_contract(self):
        project = self.meta['project']
        self.assertEqual(project['name'], 'market-data')
        self.assertEqual(project['version'], '0.1.0')
        self.assertEqual([x for x in project['dependencies'] if not x.startswith('math-sdk==')],
                         ['aiohttp>=3.10,<4', 'psycopg[binary]>=3.2,<4', 'websockets>=15,<16'])
        self.assertEqual(project['optional-dependencies'], {'ingestion':['asyncpg>=0.29,<1'], 'test':['pytest>=8,<10','pytest-asyncio>=0.24,<2']})
        self.assertEqual(project['scripts'], {'market-data':'market_data.cli:main'})
        config = self.meta['tool']['setuptools']
        self.assertEqual(config['packages'], ['market_data'])
        self.assertFalse(config['include-package-data'])
        self.assertNotIn('py-modules', config)
        self.assertEqual(config['package-data'], {'market_data':['schema.sql']})

if __name__ == '__main__': unittest.main(verbosity=2)
