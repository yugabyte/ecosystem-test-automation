"""Convert `cargo test` output into the test report JSON the pipeline reads,
one row per upstream test.

Usage:
  python3 libtest_to_json.py --tool upstream:rust-postgres --metadata meta.json \
      --skip-list skip_list.tsv --retry-list retry_list.tsv [--cm true] \
      --run <variant> <artifacts.json> <test.log> <exit code> [--run ...] \
      [--retried <variant> <retry.log> ...] > report.json

  python3 libtest_to_json.py --list-retries --metadata meta.json --retry-list retry_list.tsv \
      --run <variant> <artifacts.json> <test.log> <exit code>

meta.json is `cargo metadata --no-deps --format-version 1`; artifacts.json is
`cargo test <same args> --no-run --message-format=json`, which maps each test
binary to its package. test.log is the run's own output.

test_name is the baseline workbook's test_id: <crate>::<libtest name> for unit
tests, <crate>::test::<name> for the integration binary, <crate>::doc::<file> -
<item> for doctests (numbered #1, #2 in line order when an item has several).
script_name is the crate. A test that ran in several variants (tokio-postgres
runs with default, no and all features) is one row, FAILED if any variant
failed. Ignored tests are left out, as the pipeline counts any result other
than PASSED as a failure.

A test on the skip list gets metadata.skip_listed (and skip_reason); its
failure does not fail the run. Exits 1 if any other test failed, a variant did
not build or ran no test.

Retries: --list-retries prints libtest_name<TAB>group<TAB>first error line for
each failed test of the run whose error matches a retry_list.tsv hint; the
stage reruns each alone (up to twice) and passes each rerun's log with
--retried. A test that failed in a variant only with a matching error and
passed in any of that variant's reruns is PASSED, with metadata.flaky (the
group) and metadata.first_error.
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import upstream_skiplist  # noqa: E402

RUN = re.compile(r"^\s+Running (.+?) \((.+?)\)\s*$")
DOC = re.compile(r"^\s+Doc-tests (\S+)")
TEST = re.compile(r"^test (.+?) \.\.\. (ok|FAILED|ignored)")
SECTION = re.compile(r"^---- (.+?) stdout ----$")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
RESULT = {"ok": "PASSED", "FAILED": "FAILED", "ignored": "IGNORED"}


def packages(meta_path, artifacts_path):
    with open(meta_path) as f:
        meta = json.load(f)
    names = {p["id"]: p["name"] for p in meta["packages"]}
    libs = {}
    for p in meta["packages"]:
        for t in p["targets"]:
            if "lib" in t["kind"] or "proc-macro" in t["kind"]:
                libs[t["name"].replace("-", "_")] = p["name"]
    exes = {}
    if os.path.exists(artifacts_path):
        with open(artifacts_path) as f:
            for line in f:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                if m.get("reason") == "compiler-artifact" and m.get("executable"):
                    exes[os.path.basename(m["executable"])] = names.get(m["package_id"], "?")
    return exes, libs


def parse(log_path, exes, libs):
    """(crate, target, libtest name) -> {result, error}."""
    recs, crate, target, cur, blocks, pending = {}, "?", "?", None, {}, None
    with open(log_path, errors="replace") as f:
        # trybuild (postgres-derive-test::compile_fail) colours its output.
        lines = ANSI.sub("", f.read()).splitlines()
    for line in lines:
        m = RUN.match(line)
        if m:
            target, crate, cur = m.group(1), exes.get(os.path.basename(m.group(2)), "?"), None
            continue
        m = DOC.match(line)
        if m:
            crate, target, cur = libs.get(m.group(1), m.group(1).replace("_", "-")), "doctest", None
            continue
        m = TEST.match(line)
        if m and m.group(1).startswith("src/compile-fail/"):
            continue  # trybuild cases inside postgres-derive-test::compile_fail
        if not m and pending and line.strip() in RESULT:
            # A test's own output landed between its name and its result.
            name, res, pending = pending, line.strip(), None
        elif m:
            name, res = m.group(1), m.group(2)
        elif line.startswith("test ") and " ... " in line and not line.startswith("test result"):
            pending = line[5:].split(" ... ")[0]
            continue
        else:
            name = None
        if name is not None:
            recs[(crate, target, name)] = {"result": RESULT[res], "error": ""}
            continue
        m = SECTION.match(line)
        if m:
            cur = (crate, target, m.group(1))
            blocks[cur] = []
            continue
        if cur and (line == "failures:" or line.startswith("---- ")):
            cur = None
        if cur is not None:
            blocks[cur].append(line)
    for k, blk in blocks.items():
        if k not in recs and (k[0], k[1], k[2] + " - compile") in recs:
            k = (k[0], k[1], k[2] + " - compile")
        if k in recs:
            recs[k]["error"] = "\n".join(blk)[:6000]
    return recs, lines


def test_ids(keys):
    """test_id per (crate, target, name), as the baseline workbook builds it."""
    docs = {}
    for crate, target, name in keys:
        if target == "doctest":
            m = re.match(r"(.*?)\s*\(line (\d+)\)", name)
            if m:
                docs.setdefault((crate, m.group(1)), set()).add((int(m.group(2)), name))
    order = {}
    for (crate, _), items in docs.items():
        if len(items) > 1:
            for i, (_, name) in enumerate(sorted(items), 1):
                order[(crate, name)] = i
    out = {}
    for crate, target, name in keys:
        if target == "doctest":
            base = re.sub(r"\s*\(line \d+\)", "", name).replace(" - compile", "").rstrip(" -")
            k = order.get((crate, name))
            out[(crate, target, name)] = "%s::doc::%s%s" % (crate, base, " #%d" % k if k else "")
        elif target.startswith("tests/"):
            out[(crate, target, name)] = "%s::test::%s" % (crate, name)
        else:
            out[(crate, target, name)] = "%s::%s" % (crate, name)
    return out


def first_error(error):
    """The line after libtest's `thread '...' panicked at` line."""
    lines = [l for l in error.splitlines() if l.strip()]
    for i, l in enumerate(lines):
        if " panicked at " in l:
            return lines[i + 1][:500] if i + 1 < len(lines) else l[:500]
    return lines[0][:500] if lines else ""


def retry_candidates(recs, hints):
    """(key, group) for each failed test whose error matches a retry hint."""
    out = []
    for k, r in sorted(recs.items()):
        if r["result"] == "FAILED":
            group = upstream_skiplist.retry_group(hints, r["error"])
            if group:
                out.append((k, group))
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tool")
    p.add_argument("--metadata", required=True)
    p.add_argument("--skip-list")
    p.add_argument("--retry-list")
    p.add_argument("--list-retries", action="store_true")
    p.add_argument("--cm", default="false")
    p.add_argument("--run", nargs=4, action="append", required=True,
                   metavar=("VARIANT", "ARTIFACTS", "LOG", "EXIT_CODE"))
    p.add_argument("--retried", nargs=2, action="append", default=[], metavar=("VARIANT", "LOG"))
    args = p.parse_args()
    hints = upstream_skiplist.load_retry(args.retry_list) if args.retry_list else []

    if args.list_retries:
        for variant, artifacts, log, _ in args.run:
            if os.path.exists(log):
                exes, libs = packages(args.metadata, artifacts)
                recs, _ = parse(log, exes, libs)
                for k, group in retry_candidates(recs, hints):
                    print("\t".join((k[2], group, first_error(recs[k]["error"]).replace("\t", " "))))
        return 0
    if not (args.tool and args.skip_list):
        p.error("--tool and --skip-list are required")

    skips = {r["test_id"]: r["reason"] for r in
             upstream_skiplist.active(upstream_skiplist.load(args.skip_list), args.cm.lower() == "true")}
    rows, failed = {}, False

    def problem(name, text):
        rows[name] = {"test_name": name, "script_name": "cargo", "result": "FAILED",
                      "error_stack": text, "metadata": {"tool_name": args.tool}}

    retried = {}
    for variant, log in args.retried:
        retried.setdefault(variant, []).append(log)

    for variant, artifacts, log, code in args.run:
        if not os.path.exists(log):
            problem("cargo test (%s)" % variant, "No output: %s was not written." % log)
            failed = True
            continue
        exes, libs = packages(args.metadata, artifacts)
        recs, lines = parse(log, exes, libs)
        # A rerun's result replaces a failure only if the error matched a hint.
        reruns = {}
        for rlog in retried.get(variant, []):
            if os.path.exists(rlog):
                for k, r in parse(rlog, exes, libs)[0].items():
                    reruns.setdefault(k, []).append(r)
        flaky = {}
        for k, group in retry_candidates(recs, hints):
            if any(r["result"] == "PASSED" for r in reruns.get(k, [])):
                flaky[k] = (group, first_error(recs[k]["error"]))
            else:
                for i, r in enumerate(reruns.get(k, []), 1):
                    recs[k]["error"] += "\n[retry %d, alone] %s" % (i, r["error"] or "(no output)")
        ids = test_ids(recs)
        ran = [k for k, r in recs.items() if r["result"] != "IGNORED"]
        if int(code) != 0 and not any(recs[k]["result"] == "FAILED" for k in ran):
            # cargo failed with no failing test: a build error or a crashed binary.
            problem("cargo test (%s)" % variant,
                    "cargo exited %s with no failing test.\n%s" % (code, "\n".join(lines[-60:])))
            failed = True
        elif not ran:
            problem("cargo test (%s)" % variant, "No test ran.")
            failed = True
        for k in ran:
            r, tid = recs[k], ids[k]
            row = rows.setdefault(tid, {"test_name": tid, "script_name": k[0], "result": "PASSED",
                                        "error_stack": "", "metadata": {"tool_name": args.tool}})
            if tid in skips:
                row["metadata"].update(skip_listed=True, skip_reason=skips[tid])
            if k in flaky:
                row["metadata"].update(flaky=flaky[k][0])
                row["metadata"].setdefault("first_error", "[%s] %s" % (variant, flaky[k][1]))
            elif r["result"] == "FAILED":
                row["result"] = "FAILED"
                row["error_stack"] += "[%s] %s\n" % (variant, r["error"] or "(no output)")
    for row in rows.values():
        if row["result"] == "FAILED" and not row["metadata"].get("skip_listed"):
            failed = True
    print(json.dumps(sorted(rows.values(), key=lambda r: r["test_name"]), indent=4, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
