"""Convert pytest JUnit XML files into the test report JSON the pipeline reads.

Usage: python3 junit_to_json.py <junit.xml> [<junit.xml> ...] > report.json

Each test case becomes {test_name, script_name, result, error_stack}.
Skipped test cases are left out, because the pipeline counts any result
other than PASSED as a failure. A report that is missing, cannot be parsed,
or has no test case that ran becomes a single FAILED entry, so the pipeline
does not show the suite as passed. Run pytest with -o junit_family=xunit1,
which records each test's file.
"""
import json
import os
import sys
import xml.etree.ElementTree as ET


def suite_failure(path, reason):
    return {
        "test_name": os.path.basename(path),
        "script_name": path,
        "result": "FAILED",
        "error_stack": reason,
    }


def script_name(case):
    if case.get("file"):
        return case.get("file")
    # Without the file attribute, keep the module part of the classname
    # (tests.yb.test_x.TestCls -> tests/yb/test_x.py).
    parts = [p for p in case.get("classname", "").split(".") if p]
    while parts and parts[-1][:1].isupper():
        parts.pop()
    return "/".join(parts) + ".py" if parts else ""


def cases(path):
    if not os.path.exists(path):
        yield suite_failure(path, "JUnit report not found; the pytest run did not finish.")
        return
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as e:
        yield suite_failure(path, "JUnit report could not be parsed: %s" % e)
        return
    ran = 0
    for case in root.iter("testcase"):
        if case.find("skipped") is not None:
            continue
        ran += 1
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        yield {
            "test_name": case.get("name", ""),
            "script_name": script_name(case),
            "result": "FAILED" if problem is not None else "PASSED",
            "error_stack": "" if problem is None
            else (problem.get("message", "") + "\n" + (problem.text or "")).strip(),
        }
    if ran == 0:
        yield suite_failure(path, "No test case ran; all were skipped or none were collected.")


def main():
    report = [c for path in sys.argv[1:] for c in cases(path)]
    print(json.dumps(report, indent=4, ensure_ascii=False))


if __name__ == "__main__":
    main()
