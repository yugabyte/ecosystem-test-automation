"""Convert `dotnet test` TRX results (NUnit) into the test report JSON the
pipeline reads, one row per test.

Usage:
  python3 trx_to_json.py --tool upstream:npgsql [--skip-list skip_list.tsv] \
      [--retry-list retry_list.tsv] [--cm true] \
      --suite <suite> <dir> <run> [--suite ...] [--retried <retry.trx> ...] > report.json

  python3 trx_to_json.py --list-retries --retry-list retry_list.tsv --suite <suite> <dir> <run> ...

A suite's results are the TRX files <dir>/<run>.<n>.trx and <dir>/<run>.crashed.jsonl
that utils/dotnet_resume.py writes (one TRX per attempt; a test that crashed or
hung the test host is in crashed.jsonl and reported FAILED).

test_name is the baseline workbook's test_id: the test's NUnit full name,
fixture arguments included (e.g. `YBNpgsql.Tests.CommandTests(Multiplexing).Bug3466(False)`),
which is what an NUnit where-expression `test == "..."` matches. Data-driven
cases that NUnit names alike are one row, FAILED if any of them failed.
script_name is <suite>/<fixture>. Tests that did not run (ignored,
inconclusive, filtered out) are left out, as the pipeline counts any result
other than PASSED as a failure.

A test on the skip list (upstream_skiplist.py) gets metadata.skip_listed and
skip_reason; its failure does not fail the run. Exits 1 if any other test
failed, or a suite has no result.

Retries: --list-retries prints test_id<TAB>group<TAB>first error line for each
failed test on the retry list (by test_id, or by an error hint); the stage
reruns each alone, up to twice, and passes the reruns' TRX files with
--retried. A failed test that passed in a rerun is PASSED, with metadata.flaky
(the group) and metadata.first_error.
"""
import argparse
import glob
import json
import os
import re
import sys
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import upstream_skiplist  # noqa: E402

NS = {"t": "http://microsoft.com/schemas/VisualStudio/TeamTest/2010"}
RAN = {"Passed": "PASSED", "Failed": "FAILED", "Error": "FAILED", "Timeout": "FAILED", "Aborted": "FAILED"}
MAX_ERROR_LEN = 6000
MAX_FIRST_ERROR_LEN = 500


def parse(path):
    """test_id -> {result, error, fixture} for the tests that ran. Raises
    OSError or ET.ParseError on a missing or broken file."""
    root = ET.parse(path).getroot()
    classes = {}
    for ut in root.iterfind(".//t:TestDefinitions/t:UnitTest", NS):
        m = ut.find("t:TestMethod", NS)
        if m is not None:
            classes[ut.get("id")] = m.get("className", "")
    recs = {}
    for r in root.iterfind(".//t:Results/t:UnitTestResult", NS):
        result = RAN.get(r.get("outcome", ""))
        if result is None:
            continue
        fixture = classes.get(r.get("testId"), "")
        name = r.get("testName", "")
        fqn = name if not fixture or name.startswith(fixture + ".") else "%s.%s" % (fixture, name)
        msg = r.findtext("t:Output/t:ErrorInfo/t:Message", "", NS).strip()
        stack = r.findtext("t:Output/t:ErrorInfo/t:StackTrace", "", NS).strip()
        error = (msg + ("\n" + stack if stack else "")).strip()
        old = recs.get(fqn)
        if old and old["result"] == "FAILED":
            continue
        recs[fqn] = {"result": result, "error": error[:MAX_ERROR_LEN] if result == "FAILED" else "",
                     "fixture": fixture}
    return recs


def fixture_of(fqn):
    """The fixture part of an NUnit full name: everything before the method,
    whose arguments may contain dots."""
    end = len(fqn)
    if fqn.endswith(")"):
        depth = 0
        for i in range(len(fqn) - 1, -1, -1):
            depth += {")": 1, "(": -1}.get(fqn[i], 0)
            if depth == 0:
                end = i
                break
    return fqn[:end].rsplit(".", 1)[0] if "." in fqn[:end] else ""


def suite_results(suite, directory, run):
    """test_id -> record over every attempt of a suite run, crashed tests
    included; None when no attempt left a usable TRX."""
    recs, usable = {}, False
    paths = glob.glob(os.path.join(directory, "%s.*.trx" % glob.escape(run)))
    for path in sorted(paths, key=lambda p: int(re.search(r"\.(\d+)\.trx$", p).group(1))
                       if re.search(r"\.(\d+)\.trx$", p) else 0):
        try:
            got = parse(path)
        except (OSError, ET.ParseError):
            continue
        usable = True
        for name, r in got.items():
            if name not in recs or r["result"] == "FAILED":
                recs[name] = r
    crashed = os.path.join(directory, "%s.crashed.jsonl" % run)
    if os.path.exists(crashed):
        with open(crashed) as f:
            for line in f:
                if not line.strip():
                    continue
                c = json.loads(line)
                usable = True
                recs[c["name"]] = {"result": "FAILED", "crashed": True, "fixture": fixture_of(c["name"]),
                                   "error": "%s: %s (%s)" % (c["name"], c["reason"], c.get("log", ""))}
    for r in recs.values():
        r["suite"] = suite
    return recs if usable else None


def first_error(error):
    lines = [l for l in error.splitlines() if l.strip()]
    return lines[0][:MAX_FIRST_ERROR_LEN] if lines else ""


def retry_candidates(recs, retry_rows):
    out = []
    for name, r in sorted(recs.items()):
        if r["result"] == "FAILED" and not r.get("crashed"):
            group = upstream_skiplist.retry_group(retry_rows, r["error"], name)
            if group:
                out.append((name, group))
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tool")
    p.add_argument("--skip-list")
    p.add_argument("--retry-list")
    p.add_argument("--list-retries", action="store_true")
    p.add_argument("--cm", default="false")
    p.add_argument("--suite", nargs=3, action="append", default=[], metavar=("SUITE", "DIR", "RUN"))
    p.add_argument("--retried", action="append", default=[])
    args = p.parse_args()
    if not args.suite:
        p.error("at least one --suite")
    retry_rows = upstream_skiplist.load_retry(args.retry_list) if args.retry_list else []

    recs, broken = {}, []
    for suite, directory, run in args.suite:
        got = suite_results(suite, directory, run)
        if got is None:
            broken.append(suite)
            continue
        if not got:
            broken.append(suite)
        recs.update(got)

    if args.list_retries:
        for name, group in retry_candidates(recs, retry_rows):
            print("\t".join((name, group, first_error(recs[name]["error"]).replace("\t", " "))))
        return 0
    if not args.tool:
        p.error("--tool is required")

    skips = {}
    if args.skip_list:
        skips = {r["test_id"]: r["reason"] for r in
                 upstream_skiplist.active(upstream_skiplist.load(args.skip_list), args.cm.lower() == "true")}
    reruns = {}
    for path in args.retried:
        try:
            for name, r in parse(path).items():
                reruns.setdefault(name, []).append(r)
        except (OSError, ET.ParseError):
            continue
    flaky = {}
    for name, group in retry_candidates(recs, retry_rows):
        if any(r["result"] == "PASSED" for r in reruns.get(name, [])):
            flaky[name] = (group, first_error(recs[name]["error"]))
        else:
            for i, r in enumerate(reruns.get(name, []), 1):
                recs[name]["error"] += "\n[retry %d, alone] %s" % (i, first_error(r["error"]) or "(no result)")

    rows, failed = [], False
    for suite in broken:
        failed = True
        rows.append({"test_name": "%s: no test result" % suite, "script_name": suite, "result": "FAILED",
                     "error_stack": "dotnet test left no usable TRX for %s, or ran no test" % suite,
                     "metadata": {"tool_name": args.tool}})
    for name, r in sorted(recs.items()):
        row = {"test_name": name, "script_name": "%s/%s" % (r["suite"], r["fixture"]),
               "result": r["result"], "error_stack": r["error"], "metadata": {"tool_name": args.tool}}
        if name in skips:
            row["metadata"].update(skip_listed=True, skip_reason=skips[name])
        if r.get("crashed"):
            row["metadata"]["crashed"] = True
        if name in flaky:
            row.update(result="PASSED", error_stack="")
            row["metadata"].update(flaky=flaky[name][0], first_error=flaky[name][1])
        if row["result"] == "FAILED" and name not in skips:
            failed = True
        rows.append(row)
    print(json.dumps(rows, indent=4, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
