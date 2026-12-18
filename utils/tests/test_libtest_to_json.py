"""Tests for utils/libtest_to_json.py. Run from the repo root:

    python3 -m pytest utils/tests

data/cargo_test.log is a canned `cargo test` log: a unit-test binary, the
integration binary (with test output interleaved between a name and its
result, and a trybuild case), and doctests (one item with several examples,
a `- compile` doctest whose failure section omits the suffix, and ANSI
colour). data/expected_report.json is the converter's report for it.
"""
import json
import os
import sys

import pytest

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import libtest_to_json as lt  # noqa: E402
import upstream_skiplist  # noqa: E402

UNIT = ("yb-postgres", "unittests src/lib.rs")
INTEG = ("yb-postgres", "tests/test.rs")
DOC = ("yb-postgres-types", "doctest")


def data(name):
    return os.path.join(DATA, name)


@pytest.fixture
def recs():
    exes, libs = lt.packages(data("metadata.json"), data("artifacts.json"))
    return lt.parse(data("cargo_test.log"), exes, libs)[0]


def test_packages():
    exes, libs = lt.packages(data("metadata.json"), data("artifacts.json"))
    assert exes == {"postgres-1a2b3c": "yb-postgres", "test-4d5e6f": "yb-postgres"}
    assert libs == {"postgres": "yb-postgres", "postgres_types": "yb-postgres-types",
                    "postgres_derive": "yb-postgres-derive"}


def test_packages_without_artifacts():
    exes, _ = lt.packages(data("metadata.json"), data("missing.json"))
    assert exes == {}


def test_parse_results(recs):
    assert {k: r["result"] for k, r in recs.items()} == {
        UNIT + ("config::tests::parse",): "PASSED",
        UNIT + ("config::tests::skipped_upstream",): "IGNORED",
        UNIT + ("config::tests::fails",): "FAILED",
        INTEG + ("runtime::interleaved",): "PASSED",
        INTEG + ("runtime::interleaved_fail",): "FAILED",
        INTEG + ("types::temp_type",): "FAILED",
        DOC + ("src/lib.rs - FromSql (line 30)",): "PASSED",
        DOC + ("src/lib.rs - FromSql (line 9)",): "PASSED",
        DOC + ("src/lib.rs - FromSql (line 120)",): "PASSED",
        DOC + ("src/lib.rs - ToSql (line 50) - compile",): "FAILED",
        DOC + ("src/lib.rs - Json (line 200)",): "PASSED",
        ("unknown-crate", "doctest", "src/lib.rs - (line 3)"): "PASSED",
    }


def test_parse_interleaved_output(recs):
    # The test's own output sits between `test <name> ...` and its result.
    assert recs[INTEG + ("runtime::interleaved_fail",)]["error"] == (
        "thread 'runtime::interleaved_fail' panicked at tests/test/runtime.rs:40:9:\n"
        "called `Result::unwrap()` on an `Err` value: Error { kind: Closed }")


def test_parse_failure_sections(recs):
    assert recs[UNIT + ("config::tests::fails",)]["error"].startswith(
        "thread 'config::tests::fails' panicked at src/config.rs:10:5:\nassertion")
    # The section ends at the next `---- ` header, not at `failures:`.
    assert "temp_type" not in recs[INTEG + ("runtime::interleaved_fail",)]["error"]
    # The failure section of a `- compile` doctest is named without the suffix.
    assert recs[DOC + ("src/lib.rs - ToSql (line 50) - compile",)]["error"].startswith(
        "error[E0425]")


def test_parse_truncates_error(tmp_path):
    log = tmp_path / "long.log"
    log.write_text("test a ... FAILED\n\n---- a stdout ----\n" + "x" * 10000 + "\n")
    recs, _ = lt.parse(str(log), {}, {})
    assert len(recs[("?", "?", "a")]["error"]) == 6000


def test_doctest_ids_numbered_by_line(recs):
    ids = lt.test_ids(recs)
    # Numbered by line number, not by the order libtest prints them in.
    assert ids[DOC + ("src/lib.rs - FromSql (line 9)",)] == "yb-postgres-types::doc::src/lib.rs - FromSql #1"
    assert ids[DOC + ("src/lib.rs - FromSql (line 30)",)] == "yb-postgres-types::doc::src/lib.rs - FromSql #2"
    assert ids[DOC + ("src/lib.rs - FromSql (line 120)",)] == "yb-postgres-types::doc::src/lib.rs - FromSql #3"
    # A single example is not numbered; `- compile` is dropped.
    assert ids[DOC + ("src/lib.rs - Json (line 200)",)] == "yb-postgres-types::doc::src/lib.rs - Json"
    assert ids[DOC + ("src/lib.rs - ToSql (line 50) - compile",)] == "yb-postgres-types::doc::src/lib.rs - ToSql"
    assert ids[("unknown-crate", "doctest", "src/lib.rs - (line 3)")] == "unknown-crate::doc::src/lib.rs"


def test_unit_and_integration_ids(recs):
    ids = lt.test_ids(recs)
    assert ids[UNIT + ("config::tests::parse",)] == "yb-postgres::config::tests::parse"
    assert ids[INTEG + ("types::temp_type",)] == "yb-postgres::test::types::temp_type"


def test_first_error():
    panic = "thread 't' panicked at src/a.rs:1:1:\n\nboom\nmore"
    assert lt.first_error(panic) == "boom"
    assert lt.first_error("thread 't' panicked at src/a.rs:1:1:") == "thread 't' panicked at src/a.rs:1:1:"
    assert lt.first_error("\nplain error\n") == "plain error"
    assert lt.first_error("") == ""
    assert len(lt.first_error("y" * 1000)) == 500


def test_retry_candidates(recs):
    hints = upstream_skiplist.load_retry(data("retry_list.tsv"))
    assert lt.retry_candidates(recs, hints) == [(INTEG + ("types::temp_type",), "RP-G01")]


def run_main(monkeypatch, capsys, *args):
    monkeypatch.chdir(DATA)
    monkeypatch.setattr(sys, "argv", ["libtest_to_json.py"] + list(args))
    rc = lt.main()
    return rc, capsys.readouterr().out


def test_report(monkeypatch, capsys):
    rc, out = run_main(
        monkeypatch, capsys,
        "--tool", "upstream:rust-postgres", "--metadata", "metadata.json",
        "--skip-list", "skip_list.tsv", "--retry-list", "retry_list.tsv",
        "--run", "all", "artifacts.json", "cargo_test.log", "101",
        "--run", "nodefault", "artifacts.json", "missing.log", "0",
        "--run", "allfeat", "artifacts.json", "no_tests.log", "0",
        "--run", "broken", "artifacts.json", "build_failed.log", "101",
        "--retried", "all", "retry_pass.log")
    with open(data("expected_report.json")) as f:
        assert json.loads(out) == json.load(f)
    assert rc == 1


def test_report_passes_with_only_skip_listed_and_flaky_failures(monkeypatch, capsys, tmp_path):
    log = tmp_path / "run.log"
    with open(data("cargo_test.log")) as f:
        text = f.read()
    # Leave only the skip-listed failure and the one the retry turns flaky.
    text = text.replace("runtime::interleaved_fail ... server said: goodbye\nFAILED",
                        "runtime::interleaved_fail ... ok")
    text = text.replace("ToSql (line 50) - compile ... FAILED", "ToSql (line 50) - compile ... ok")
    log.write_text(text)
    rc, out = run_main(
        monkeypatch, capsys,
        "--tool", "upstream:rust-postgres", "--metadata", "metadata.json",
        "--skip-list", "skip_list.tsv", "--retry-list", "retry_list.tsv",
        "--run", "all", "artifacts.json", str(log), "101",
        "--retried", "all", "retry_pass.log")
    rows = {r["test_name"]: r for r in json.loads(out)}
    assert rows["yb-postgres::config::tests::fails"]["metadata"]["skip_listed"] is True
    assert rows["yb-postgres::test::types::temp_type"]["result"] == "PASSED"
    assert rows["yb-postgres::test::types::temp_type"]["metadata"]["flaky"] == "RP-G01"
    assert rc == 0


def test_list_retries(monkeypatch, capsys):
    rc, out = run_main(
        monkeypatch, capsys,
        "--list-retries", "--metadata", "metadata.json", "--retry-list", "retry_list.tsv",
        "--run", "all", "artifacts.json", "cargo_test.log", "101")
    assert rc == 0
    name, group, first = out.rstrip("\n").split("\t")
    assert (name, group) == ("types::temp_type", "RP-G01")
    assert first.startswith("called `Result::unwrap()`")
