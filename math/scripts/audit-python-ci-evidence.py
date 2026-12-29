"""Audit original CI evidence without rewriting test reports."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def audit_report(xml_path, log_path):
    root = ET.parse(xml_path).getroot()
    suites = list(root.iter("testsuite"))
    cases = list(root.iter("testcase"))
    counts = Counter("errors" if c.find("error") is not None else
                     "failures" if c.find("failure") is not None else
                     "skipped" if c.find("skipped") is not None else
                     "passed" for c in cases)
    unique = len({(c.get("classname"), c.get("name")) for c in cases})
    headers = {k: sum(int(s.attrib[k]) for s in suites)
               for k in ("tests", "errors", "failures", "skipped")}
    log = log_path.read_text(encoding="utf-8", errors="replace")
    collected = re.findall(r"collected\s+(\d+)\s+items?", log)
    summary = [line for line in log.splitlines() if "passed" in line and " in " in line and line.strip().startswith("=")]
    errors = []
    if not cases or unique != len(cases):
        errors.append("EMPTY_OR_DUPLICATE_CASES")
    # pytest>=9 counts each reported subtest in the junit "tests" header but
    # emits no <testcase> for a passing subtest; reconcile with the console
    # summary, which reports them only under -o verbosity_subtests=1.
    subtests = re.search(r"\b(\d+)\s+subtests passed\b", summary[-1]) if summary else None
    subtests_passed = int(subtests[1]) if subtests else 0
    if headers["tests"] > len(cases) and subtests is None:
        errors.append("SUBTEST_SUMMARY_REQUIRED")
    if headers["tests"] != len(cases) + subtests_passed:
        errors.append("JUNIT_HEADER_COUNT_MISMATCH")
    for key in ("errors", "failures", "skipped"):
        if headers[key] != counts[key]:
            errors.append("JUNIT_" + key.upper() + "_MISMATCH")
    # A module-level importorskip is emitted as a JUnit skipped testcase but
    # was never a collected test item. Reconcile only these explicit records.
    collection_skipped=sum(c.find('skipped') is not None and not c.get('classname') for c in cases)
    declared_skips=re.findall(r"collected\s+\d+\s+items?\s*/\s*(\d+)\s+skipped",log)
    if collection_skipped and declared_skips != [str(collection_skipped)]:
        errors.append("COLLECTION_SKIP_COUNT_MISMATCH")
    if collected != [str(len(cases)-collection_skipped)]:
        errors.append("COLLECTED_CASE_COUNT_MISMATCH")
    expected = {"passed": counts["passed"], "skipped": counts["skipped"],
                "failed": counts["failures"], "error": counts["errors"]}
    if not summary or any(int((re.search(r"\b(\d+)\s+" + key + r"s?\b", summary[-1]) or ["", "0"])[1]) != value
                          for key, value in expected.items()):
        errors.append("LOG_RESULT_COUNT_MISMATCH")
    return {"headers": headers, "actual_cases": len(cases), "unique_cases": unique,
            "actual_outcomes": dict(counts), "collected": collected,
            "header_delta": headers["tests"] - len(cases), "subtests_passed": subtests_passed,
            "subtest_summary_present": subtests is not None,
            "errors": errors}


def main(expected_head):
    evidence = {"head": expected_head, "files_sha256": {}, "reports": {}, "errors": []}
    try:
        actual = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        if actual != expected_head:
            evidence["errors"].append("SOURCE_HEAD_MISMATCH")
        wheels = sorted(Path("dist").glob("math_sdk-*.whl"))
        if len(wheels) != 1:
            raise ValueError("EXPECTED_ONE_WHEEL")
        wheel = wheels[0]
        wheel_hash = digest(wheel)
        evidence["wheel"] = {"path": wheel.as_posix(), "sha256": wheel_hash, "size": wheel.stat().st_size}
        install = Path("math-wheel-install.log").read_text(encoding="utf-8")
        matches = re.findall(r"^SHA256 ([0-9a-f]{64}) (\S+)\s*$", install, re.M)
        if matches != [(wheel_hash, wheel.name)]:
            evidence["errors"].append("WHEEL_INSTALL_DIGEST_MISMATCH")
        verifier = json.loads(Path("math-scientific-wheel.json").read_text(encoding="utf-8"))
        if verifier.get("head") != expected_head or verifier.get("evidence") != "INSTALLED_RECORD_AND_COMMITTED_BYTES_ONLY":
            evidence["errors"].append("VERIFIER_RECEIPT_MISMATCH")
        if "INVERSE_REJECTED RECORD_MISMATCH:python/history_scientific_worker.py" not in Path("math-scientific-inverse.log").read_text(encoding="utf-8"):
            evidence["errors"].append("INVERSE_RECEIPT_MISSING")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        evidence["errors"].append(str(exc))
    for stem in ("math-pytest", "math-cli-admission"):
        try:
            result = audit_report(Path(stem + ".xml"), Path(stem + ".log"))
            evidence["reports"][stem] = result
            evidence["errors"].extend(stem + ":" + error for error in result["errors"])
        except (OSError, ValueError, KeyError, ET.ParseError) as exc:
            evidence["errors"].append(stem + ":" + str(exc))
    for path in [*Path("dist").glob("math_sdk-*.whl"), *map(Path, (
        "math-pytest.xml", "math-cli-admission.xml", "math-pytest.log",
        "math-cli-admission.log", "math-wheel-install.log", "math-scientific-wheel.json",
        "math-scientific-inverse.log"))]:
        if path.is_file():
            evidence["files_sha256"][path.as_posix()] = digest(path)
    output = json.dumps(evidence, sort_keys=True, indent=2)
    Path("math-ci-evidence.json").write_text(output + "\n", encoding="utf-8")
    print(output)
    return 1 if evidence["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
