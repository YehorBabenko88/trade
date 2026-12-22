"""The canonical UNI build cell is exact (Ubuntu 24.04 x86_64 CPython 3.13), not 'any Linux 3.13'."""
import importlib.util
import pathlib
import sys
import unittest
from unittest import mock

_PATH = pathlib.Path(__file__).resolve().parents[1] / 'scripts' / 'qualify_four_owner.py'
_SPEC = importlib.util.spec_from_file_location('qualify_four_owner_profile_under_test', _PATH)
q = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(q)

_UBUNTU = {'ID': 'ubuntu', 'VERSION_ID': '24.04'}


class CanonicalProfileTests(unittest.TestCase):
    def _profile(self, release=_UBUNTU, machine='x86_64', version=(3, 13, 1), impl='cpython'):
        with mock.patch('platform.freedesktop_os_release', return_value=dict(release)), \
             mock.patch('platform.machine', return_value=machine), \
             mock.patch.object(q.sys, 'version_info', version), \
             mock.patch.object(q.sys.implementation, 'name', impl):
            return q.canonical_build_profile()

    def test_exact_canonical_cell_is_accepted(self):
        profile = self._profile()
        self.assertEqual((profile['os_id'], profile['os_version_id'], profile['machine'], profile['python']),
                         ('ubuntu', '24.04', 'x86_64', (3, 13)))

    def test_every_deviation_is_refused(self):
        cases = {
            'other_distribution': dict(release={'ID': 'debian', 'VERSION_ID': '12'}),
            'other_ubuntu': dict(release={'ID': 'ubuntu', 'VERSION_ID': '22.04'}),
            'no_os_release': dict(release={}),
            'arm64': dict(machine='aarch64'),
            'python_3_12': dict(version=(3, 12, 9)),
            'python_3_14': dict(version=(3, 14, 0)),
            'pypy': dict(impl='pypy'),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                with self.assertRaisesRegex(ValueError, 'UNI_CANONICAL_BUILD_PLATFORM'):
                    self._profile(**kwargs)


if __name__ == '__main__':
    unittest.main()
