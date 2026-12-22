"""Source-pin qualification for the active candidate, not historical equality.

Run explicitly with full historical Git objects available. This is separate
from installed runtime tests and is mandatory in the history qualification job.
"""
import importlib.util
import pathlib
import subprocess
import unittest

ROOT=pathlib.Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('history_parity',ROOT/'scripts/history/parity.py')
parity=importlib.util.module_from_spec(spec)
spec.loader.exec_module(parity)


def blob(ref,path):
    return subprocess.check_output(['git','--no-replace-objects','-C',str(ROOT),'show',ref+':'+path],timeout=10)


class CandidateProfileContract(unittest.TestCase):
    def setUp(self):
        self.original={p:blob(parity.HISTORY,p) for p in parity.ORIGINAL_KERNEL_SHA256}
        self.current={p:blob(parity.CANDIDATE_REFERENCE,p) for p in parity.CANDIDATE_BLOBS}

    def test_candidate_explicit_delta_not_semantic_parity(self):
        result=parity.validate_candidate_profile(self.original,self.current)
        self.assertEqual(result['changed_kernel_paths'],list(parity.CANDIDATE_CHANGED))
        self.assertEqual(len(result['preserved_original_kernel_sha256']),3)
        self.assertEqual(result['semantic_equivalence'],'NOT_CLAIMED_BY_SOURCE_PROFILE')
        self.assertEqual(result['numerical_qualification'],'SEPARATE_REQUIRED')

    def test_original_profile_cannot_accept_candidate(self):
        with self.assertRaises(ValueError):
            parity.validate_kernel_profile(parity.RESEARCH_PROFILE,self.original,self.current)

    def test_modified_candidate_refuses_each_blob(self):
        for path in self.current:
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError,'CANDIDATE_KERNEL_PROFILE_PIN_MISMATCH'):
                    parity.validate_candidate_profile(self.original,{**self.current,path:self.current[path]+b'\n'})

    def test_changed_original_and_reintroduced_sizing_refuse(self):
        path=parity.SIZING_PATH
        with self.assertRaisesRegex(ValueError,'HISTORY_REFERENCE_PIN_MISMATCH'):
            parity.validate_candidate_profile({**self.original,path:b'wrong'},self.current)
        with self.assertRaisesRegex(ValueError,'CANDIDATE_KERNEL_PROFILE_PATHS'):
            parity.validate_candidate_profile(self.original,{**self.current,path:self.original[path]})


if __name__=='__main__':
    unittest.main(verbosity=2)
