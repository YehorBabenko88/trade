"""The receivers-only Windows dependency candidate must not depend on donor manifests."""
import hashlib
import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CAND = ROOT / "integration" / "windows-candidate-receivers"
DONORS = re.compile(r"strattester|meta_analyse|meta-analyse", re.I)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ReceiversOnlyCandidate(unittest.TestCase):
    def setUp(self):
        self.prov = json.loads((CAND / "input-provenance.json").read_text(encoding="utf-8"))
        self.lock = (CAND / self.prov["lock_file"]).read_text(encoding="utf-8")

    def test_no_donor_inputs_or_annotations(self):
        self.assertEqual(self.prov["donor_inputs"], [])
        for item in self.prov["inputs"]:
            self.assertIsNone(DONORS.search(item["path"]), item["path"])
        self.assertIsNone(DONORS.search(self.prov["resolution_command"]))
        self.assertIsNone(DONORS.search(self.lock))

    def test_lock_and_local_inputs_are_pinned(self):
        self.assertEqual(sha(CAND / self.prov["lock_file"]), self.prov["lock_sha256"])
        local = {i["path"]: i["sha256"] for i in self.prov["inputs"] if i["path"].startswith("unified-system/")}
        self.assertEqual(len(local), 2)
        for path, digest in local.items():
            self.assertEqual(sha(ROOT / path.removeprefix("unified-system/")), digest)

    def test_every_requirement_is_hash_pinned(self):
        pins = re.findall(r"^([a-z0-9][a-z0-9._-]*)==([^ \\\n]+)", self.lock, re.M)
        self.assertEqual(len(pins), self.prov["candidate_wheels_packages"])
        blocks = re.split(r"^(?=[a-z0-9])", self.lock, flags=re.M)[1:]
        self.assertTrue(all("--hash=sha256:" in b for b in blocks))

    def test_uni_runtime_imports_are_covered(self):
        names = {n for n, _ in re.findall(r"^([a-z0-9][a-z0-9._-]*)==([^ \\\n]+)", self.lock, re.M)}
        for needed in ("cryptography", "httpx", "jsonschema", "psutil", "tzdata"):
            self.assertIn(needed, names)

    def test_historical_candidate_is_preserved(self):
        old = json.loads((ROOT / "integration/windows-candidate/input-provenance.json").read_text(encoding="utf-8"))
        self.assertEqual(sha(ROOT / "integration/windows-candidate" / old["lock_file"]), old["lock_sha256"])


if __name__ == "__main__":
    unittest.main()
