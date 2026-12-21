"""Tests for utils/rspec_to_json.py and ruby-pg-upstream/retry.py. Run from
the repo root:

    python3 -m pytest utils/tests
"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "ruby-pg-upstream"))
import rspec_to_json as rj  # noqa: E402
import retry  # noqa: E402

F = "./spec/pg/connection_spec.rb"
T = "spec/pg/connection_spec.rb::YSQL::Connection "


def ex(desc, status, n, error="", file=F, **kw):
    return {"file_path": file, "description": "YSQL::Connection " + desc, "id": "%s[1:%d]" % (file, n),
            "status": status, "error": error, **kw}


@pytest.fixture
def files(tmp_path):
    def make(examples, retries=(), skip_rows=(), log=""):
        e = tmp_path / "examples.jsonl"
        e.write_text("".join(json.dumps(x) + "\n" for x in examples) + "not json\n")
        r = tmp_path / "retries.jsonl"
        r.write_text("".join(json.dumps(x) + "\n" for x in retries))
        s = tmp_path / "skip_list.tsv"
        s.write_text("# generated\ntest_id\twhen\treason\tcrate\ttest_path\n"
                     + "".join("%s\t%s\t%s\t\t\n" % row for row in skip_rows))
        lg = tmp_path / "rspec.log"
        lg.write_text(log)
        return str(e), str(r), str(s), str(lg)
    return make


def run(capsys, examples, code, log=None, retries=None, skip=None, cm="false"):
    argv = ["--skip-list", skip, "--cm", cm] if skip else []
    argv += [examples, str(code)] + ([log or "", retries] if retries else [log] if log else [])
    rc = rj.main(argv)
    return rc, {r["test_name"]: r for r in json.loads(capsys.readouterr().out)}


def test_rows_named_by_test_id(files, capsys):
    e, _, _, _ = files([
        ex("works", "passed", 1),
        ex("works", "failed", 2, "boom"),  # same description in one file: one row
        ex("later", "pending", 3),
        # A shared example: the spec file is the id's, not file_path's.
        dict(ex("shared", "passed", 1), id="./spec/pg/connection_sync_spec.rb[1:1]"),
    ])
    rc, rows = run(capsys, e, 1)
    assert set(rows) == {T + "works", "spec/pg/connection_sync_spec.rb::YSQL::Connection shared"}
    assert rows[T + "works"]["result"] == "FAILED"
    assert rows[T + "works"]["script_name"] == "spec/pg/connection_spec.rb"
    assert rows[T + "works"]["metadata"] == {"tool_name": "upstream:ruby-pg"}
    assert rc == 1


def test_skip_listed_failure_does_not_fail(files, capsys):
    e, _, s, _ = files([ex("works", "passed", 1), ex("lo", "failed", 2, "lo_create failed"),
                        ex("copy", "failed", 3, "CRASHED", crashed=True)],
                       skip_rows=[(T + "lo", "always", "RPG-03: Large objects"),
                                  (T + "copy", "always", "RPG-08, YB issue pending")])
    rc, rows = run(capsys, e, 1, skip=s)
    assert rows[T + "lo"]["result"] == "FAILED"
    assert rows[T + "lo"]["metadata"]["skip_listed"] is True
    assert rows[T + "lo"]["metadata"]["skip_reason"] == "RPG-03: Large objects"
    assert rows[T + "copy"]["metadata"]["crashed"] is True
    assert "skip_listed" not in rows[T + "works"]["metadata"]
    assert rc == 0


def test_cm_entry_applies_only_with_cm(files, capsys):
    e, _, s, _ = files([ex("eof", "failed", 1, "SSL SYSCALL error: EOF detected")],
                       skip_rows=[(T + "eof", "cm", "RPG-21")])
    assert run(capsys, e, 1, skip=s, cm="false")[0] == 1
    rc, rows = run(capsys, e, 1, skip=s, cm="true")
    assert rc == 0 and rows[T + "eof"]["metadata"]["skip_listed"] is True


def test_flaky_pass_after_retry(files, capsys):
    e, r, _, _ = files([ex("notify", "failed", 1, "expected: 'x' got: nil"), ex("works", "passed", 2)],
                       retries=[{"test_id": T + "notify", "group": "RPG-01", "attempt": 1,
                                 "status": "failed", "error": "again"},
                                {"test_id": T + "notify", "group": "RPG-01", "attempt": 2,
                                 "status": "passed", "error": ""}])
    rc, rows = run(capsys, e, 1, retries=r)
    n = rows[T + "notify"]
    assert n["result"] == "PASSED" and n["error_stack"] == ""
    assert n["metadata"]["flaky"] == "RPG-01"
    assert n["metadata"]["first_error"].startswith("expected: 'x' got: nil")
    assert "[retry 1, alone] again" in n["metadata"]["first_error"]
    assert rc == 0


def test_retries_that_all_fail(files, capsys):
    e, r, _, _ = files([ex("notify", "failed", 1, "first")],
                       retries=[{"test_id": T + "notify", "group": "RPG-01", "attempt": i,
                                 "status": "failed", "error": "again %d" % i} for i in (1, 2)])
    rc, rows = run(capsys, e, 1, retries=r)
    n = rows[T + "notify"]
    assert n["result"] == "FAILED" and "flaky" not in n["metadata"]
    assert n["error_stack"] == "first\n[retry 1, alone] again 1\n[retry 2, alone] again 2\n"
    assert rc == 1


def test_no_examples(files, capsys, tmp_path):
    _, _, _, lg = files([], log="LoadError: cannot load such file -- ysql\n")
    rc, rows = run(capsys, str(tmp_path / "missing.jsonl"), 1, log=lg)
    assert rc == 1 and rows["rspec"]["result"] == "FAILED"
    assert "LoadError" in rows["rspec"]["error_stack"]


def test_error_outside_examples(files, capsys):
    e, _, _, lg = files([ex("works", "passed", 1)],
                        log="An error occurred while loading ./spec/pg/x_spec.rb.\nNameError\n"
                            "1 error occurred outside of examples\n")
    rc, rows = run(capsys, e, 1, log=lg)
    assert rc == 1
    assert rows["rspec (outside examples)"]["error_stack"].startswith("An error occurred while loading")


def test_nonzero_exit_without_failing_example(files, capsys):
    e, _, _, lg = files([ex("works", "passed", 1)], log="killed\n")
    rc, rows = run(capsys, e, 137, log=lg)
    assert rc == 1 and "rspec exited 137 with no failing example" in rows["rspec"]["error_stack"]
    # Passing and only-flaky failures with rspec's exit 1 are fine.
    e, r, _, _ = files([ex("notify", "failed", 1, "x")],
                       retries=[{"test_id": T + "notify", "group": "RPG-01", "attempt": 1,
                                 "status": "passed"}])
    assert run(capsys, e, 1, retries=r)[0] == 0
    e, _, _, _ = files([ex("works", "passed", 1)])
    assert run(capsys, e, 0)[0] == 0


def test_retry_reruns_only_listed_failures(tmp_path, capsys):
    e = tmp_path / "examples.jsonl"
    e.write_text("".join(json.dumps(x) + "\n" for x in [
        ex("notify", "failed", 1, "got: nil"), ex("other", "failed", 2, "got: nil"),
        ex("passes", "passed", 3)]))
    lst = tmp_path / "retry_list.tsv"
    lst.write_text("# generated\ntest_id\tgroup_id\treason\n"
                   "%snotify\tRPG-01\tRPG-01: lag\n%spasses\tRPG-01\tRPG-01: lag\n" % (T, T))
    fake = tmp_path / "fake_rspec.py"
    # Fails the first rerun and passes the second, writing to RSPEC_EXAMPLES_OUT
    # as yb_external_server.rb does.
    fake.write_text(
        "import json, os, sys\n"
        "c = os.path.join(os.path.dirname(os.environ['RSPEC_EXAMPLES_OUT']), 'count')\n"
        "n = int(open(c).read()) + 1 if os.path.exists(c) else 1\n"
        "open(c, 'w').write(str(n))\n"
        "open(os.environ['RSPEC_EXAMPLES_OUT'], 'a').write(json.dumps({'id': sys.argv[-1], "
        "'status': 'passed' if n > 1 else 'failed', 'error': '' if n > 1 else 'still nil'}) + '\\n')\n")
    out = tmp_path / "retries.jsonl"
    assert retry.main(["retry.py", str(e), str(lst), str(out), sys.executable, str(fake)]) == 0
    got = [json.loads(x) for x in out.read_text().splitlines()]
    assert got == [
        {"test_id": T + "notify", "group": "RPG-01", "attempt": 1, "status": "failed", "error": "still nil"},
        {"test_id": T + "notify", "group": "RPG-01", "attempt": 2, "status": "passed", "error": ""},
    ]
    assert "RETRY " + T + "notify (RPG-01): attempt 2/2 passed" in capsys.readouterr().out
