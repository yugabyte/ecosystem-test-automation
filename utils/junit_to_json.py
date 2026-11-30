"""Convert pytest JUnit XML files into the test report JSON the pipeline reads.

Usage: python3 junit_to_json.py <junit.xml> [<junit.xml> ...] > report.json

Each test case becomes {test_name, script_name, result, error_stack}.
Skipped test cases are left out, because the pipeline counts any result
other than PASSED as a failure.
"""
import json
import os
import sys
import xml.etree.ElementTree as ET


def cases(path):
    if not os.path.exists(path):
        yield {
            "test_name": os.path.basename(path),
            "script_name": path,
            "result": "FAILED",
            "error_stack": "JUnit report not found; the pytest run did not finish.",
        }
        return
    for case in ET.parse(path).getroot().iter("testcase"):
        if case.find("skipped") is not None:
            continue
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        script = case.get("classname", "").replace(".", "/") + ".py"
        yield {
            "test_name": case.get("name", ""),
            "script_name": script,
            "result": "FAILED" if problem is not None else "PASSED",
            "error_stack": "" if problem is None
            else (problem.get("message", "") + "\n" + (problem.text or "")).strip(),
        }


def main():
    report = [c for path in sys.argv[1:] for c in cases(path)]
    print(json.dumps(report, indent=4, ensure_ascii=False))


if __name__ == "__main__":
    main()
