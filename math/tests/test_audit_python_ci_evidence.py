"""The CI evidence audit must reconcile real pytest junit output with subtests."""
import importlib.util
import re
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

AUDIT = Path(__file__).resolve().parents[1] / "scripts" / "audit-python-ci-evidence.py"


@pytest.fixture(scope="module")
def audit():
    if not AUDIT.is_file():
        pytest.skip("source checkout scripts/ not present")
    spec = importlib.util.spec_from_file_location("audit_python_ci_evidence", AUDIT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(tmp_path, body, extra=()):
    (tmp_path / "test_sample.py").write_text(textwrap.dedent(body), encoding="utf-8")
    xml, log = tmp_path / "r.xml", tmp_path / "r.log"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-ra", "-o", "verbosity_subtests=1", "-p", "no:cacheprovider",
         "--junitxml", str(xml), "test_sample.py", *extra],
        cwd=tmp_path, capture_output=True, text=True, timeout=120)
    log.write_text(result.stdout, encoding="utf-8")
    return xml, log


def test_passing_subtests_reconcile_header(audit, tmp_path):
    xml, log = _run(tmp_path, """
        import unittest
        class T(unittest.TestCase):
            def test_loop(self):
                for i in range(4):
                    with self.subTest(i=i):
                        pass
            def test_plain(self):
                pass
        """)
    report = audit.audit_report(xml, log)
    assert report["errors"] == []
    assert report["actual_cases"] == 2
    assert report["header_delta"] == report["subtests_passed"] == 4


def test_header_inflation_without_subtests_is_refused(audit, tmp_path):
    xml, log = _run(tmp_path, """
        def test_one():
            pass
        """)
    raw = xml.read_text(encoding="utf-8")
    assert 'tests="1"' in raw
    xml.write_text(raw.replace('tests="1"', 'tests="5"', 1), encoding="utf-8")
    assert "JUNIT_HEADER_COUNT_MISMATCH" in audit.audit_report(xml, log)["errors"]


def test_missing_subtest_summary_is_refused(audit, tmp_path):
    xml, log = _run(tmp_path, """
        import unittest
        class T(unittest.TestCase):
            def test_loop(self):
                for i in range(4):
                    with self.subTest(i=i):
                        pass
    """)
    original_xml = xml.read_bytes()
    original_log = log.read_text(encoding="utf-8")
    good = audit.audit_report(xml, log)
    assert good["errors"] == []
    assert good["header_delta"] == 4
    # Model the default console verbosity: preserve the real XML and remove
    # only the explicit passing-subtests count from the real console summary.
    hidden, changed = re.subn(r", 4 subtests passed(?= in )", "", original_log)
    assert changed == 1
    log.write_text(hidden, encoding="utf-8")
    bad = audit.audit_report(xml, log)
    assert "SUBTEST_SUMMARY_REQUIRED" in bad["errors"]
    assert "JUNIT_HEADER_COUNT_MISMATCH" in bad["errors"]
    assert bad["subtest_summary_present"] is False
    assert good["subtest_summary_present"] is True
    assert xml.read_bytes() == original_xml
    log.write_text(original_log, encoding="utf-8")
    assert audit.audit_report(xml, log)["errors"] == []


def test_no_subtests_does_not_require_summary(audit, tmp_path):
    xml, log = _run(tmp_path, "def test_one(): pass")
    report = audit.audit_report(xml, log)
    assert report["errors"] == []


def test_module_level_skip_is_not_a_collected_test_item(audit, tmp_path):
    (tmp_path/'test_optional.py').write_text(
        "import pytest\npytest.skip('optional dependency missing', allow_module_level=True)\n",encoding='utf-8')
    xml, log = _run(tmp_path, "def test_one():\n    assert True\n", ['test_optional.py'])
    report = audit.audit_report(xml, log)
    assert report['errors'] == []
    assert report['actual_cases'] == 2
    assert report["header_delta"] == 0
    assert report["subtest_summary_present"] is False
