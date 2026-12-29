"""Tests for utils/trx_to_json.py, utils/dotnet_resume.py's where-expressions,
utils/upstream_skiplist.py's nunit path and utils/dotnet_tfm.py. Run from the
repo root:

    python3 -m pytest utils/tests

data/nunit/ is what dotnet_resume.py wrote for a small NUnit project
(CT.A: A1, A2("x\"y"), both pass; CT.B: B1 calls Environment.FailFast, B2
passes; CT.C: C1 sleeps past --blame-hang-timeout, C2 fails): ct.1.trx is the
first, aborted attempt, ct.2..ct.8 the fixture and single-test attempts,
ct.crashed.jsonl the two tests that aborted alone. retry-pass.trx is ct.8.trx
with C2 passing, as a rerun. workbook.json is a cut-down baseline workbook.
"""
import json
import os
import subprocess
import sys

import pytest

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "nunit")
UTILS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, UTILS)
import dotnet_resume  # noqa: E402
import dotnet_tfm  # noqa: E402
import trx_to_json as tj  # noqa: E402
import upstream_skiplist as us  # noqa: E402

A2 = 'CT.A.A2("x\\"y")'


def run(*args):
    p = subprocess.run([sys.executable, os.path.join(UTILS, "trx_to_json.py")] + list(args),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return p.returncode, p.stdout


def report(*args):
    rc, out = run("--tool", "upstream:npgsql", "--suite", "Npgsql.Tests", DATA, "ct", *args)
    return rc, {r["test_name"]: r for r in json.loads(out)}


def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def test_parse_names_and_fixtures():
    recs = tj.parse(os.path.join(DATA, "ct.2.trx"))
    assert {k: (r["result"], r["fixture"]) for k, r in recs.items()} == {
        "CT.A.A1": ("PASSED", "CT.A"), A2: ("PASSED", "CT.A")}


def test_parse_failure_keeps_error():
    recs = tj.parse(os.path.join(DATA, "ct.8.trx"))
    assert recs["CT.C.C2"]["result"] == "FAILED"
    assert "nope" in recs["CT.C.C2"]["error"]


@pytest.mark.parametrize("name, fixture", [
    ("YBNpgsql.Tests.ConnectionTests(Multiplexing).ConnectionString_Host(\"a.b\")",
     "YBNpgsql.Tests.ConnectionTests(Multiplexing)"),
    ("YBNpgsql.PluginTests.GeoJSONTests.Write(YBNpgsql.PluginTests.GeoJSONTests+TestData)",
     "YBNpgsql.PluginTests.GeoJSONTests"),
    ("CT.B.B1", "CT.B"),
])
def test_fixture_of(name, fixture):
    assert tj.fixture_of(name) == fixture


def test_every_test_gets_a_result():
    recs = tj.suite_results("Npgsql.Tests", DATA, "ct")
    assert {k: r["result"] for k, r in recs.items()} == {
        "CT.A.A1": "PASSED", A2: "PASSED", "CT.B.B1": "FAILED", "CT.B.B2": "PASSED",
        "CT.C.C1": "FAILED", "CT.C.C2": "FAILED"}
    assert recs["CT.B.B1"]["crashed"] and "crashed the test host" in recs["CT.B.B1"]["error"]
    assert "hung" in recs["CT.C.C1"]["error"]


def test_report_fails_on_failures():
    rc, rows = report()
    assert rc == 1
    assert rows["CT.B.B1"]["metadata"] == {"tool_name": "upstream:npgsql", "crashed": True}
    assert rows["CT.A.A1"]["script_name"] == "Npgsql.Tests/CT.A"


def test_skip_listed_failures_pass(tmp_path):
    skip = write(tmp_path, "skip.tsv", "test_id\twhen\treason\tcrate\ttest_path\n"
                 "CT.B.B1\talways\tNPG-90: crash\t\t\n"
                 "CT.C.C1\talways\tNPG-91: hang\t\t\n"
                 "CT.C.C2\tcm\tNPG-92: cm only\t\t\n")
    rc, rows = report("--skip-list", skip, "--cm", "true")
    assert rc == 0
    assert rows["CT.C.C2"]["metadata"]["skip_reason"] == "NPG-92: cm only"
    rc, _ = report("--skip-list", skip, "--cm", "false")
    assert rc == 1


def test_retry_passes_as_flaky(tmp_path):
    retry = write(tmp_path, "retry.tsv", "test_id\tgroup_id\treason\nCT.C.C2\tNPG-93\tflaky\n")
    rc, out = run("--list-retries", "--retry-list", retry, "--suite", "Npgsql.Tests", DATA, "ct")
    assert rc == 0 and out.split("\t")[:2] == ["CT.C.C2", "NPG-93"]
    _, rows = report("--retry-list", retry, "--retried", os.path.join(DATA, "retry-pass.trx"))
    assert rows["CT.C.C2"]["result"] == "PASSED"
    assert rows["CT.C.C2"]["metadata"]["flaky"] == "NPG-93"
    assert "nope" in rows["CT.C.C2"]["metadata"]["first_error"]
    # A rerun that fails again keeps the failure, with the rerun's error.
    _, rows = report("--retry-list", retry, "--retried", os.path.join(DATA, "ct.8.trx"))
    assert rows["CT.C.C2"]["result"] == "FAILED" and "[retry 1, alone]" in rows["CT.C.C2"]["error_stack"]


def test_crashed_tests_are_not_retried(tmp_path):
    retry = write(tmp_path, "retry.tsv", "test_id\tgroup_id\treason\nCT.B.B1\tNPG-93\tflaky\n")
    _, out = run("--list-retries", "--retry-list", retry, "--suite", "Npgsql.Tests", DATA, "ct")
    assert out == ""


def test_missing_suite_is_a_failure(tmp_path):
    rc, out = run("--tool", "t", "--suite", "Npgsql.PluginTests", str(tmp_path), "Npgsql.PluginTests")
    rows = json.loads(out)
    assert rc == 1 and rows[0]["test_name"] == "Npgsql.PluginTests: no test result"


def test_where_expressions():
    assert dotnet_resume.where_literal('A2("x\\"y")') == '"A2(\\"x\\\\\\"y\\")"'
    assert dotnet_resume.not_names(["b", "a"]) == 'test != "a" and test != "b"'
    assert dotnet_resume.any_name(["a"]) == '(test == "a")'


def test_skiplist_nunit(tmp_path):
    with open(os.path.join(DATA, "workbook.json")) as f:
        wb = json.load(f)
    rows = {r["test_id"]: r for r in us.load(write(tmp_path, "s.tsv", us.generate("npgsql", wb)))}
    assert {t: r["when"] for t, r in rows.items()} == {
        "YBNpgsql.Tests.LargeObjectTests.Test": "always",
        "YBNpgsql.Tests.SecurityTests.ScramPlus": "cm"}
    assert rows["YBNpgsql.Tests.LargeObjectTests.Test"]["reason"] == (
        "NPG-05: Large objects are not supported (https://github.com/yugabyte/yugabyte-db/issues/25318)")
    active = {r["test_id"] for r in us.active(list(rows.values()), cm=False)}
    assert active == {"YBNpgsql.Tests.LargeObjectTests.Test"}
    # Flaky groups are retried, not skipped.
    assert [(r["test_id"], r["group_id"]) for r in us.load_retry(write(tmp_path, "r.tsv", us.retry_list("npgsql", wb)))] == [
        ("YBNpgsql.Tests.CommandTests.Timeout", "J8399-4"),
        ("YBNpgsql.Tests.CopyTests(NonMultiplexing).Prepended_messages", "NPG-19"),
        ("YBNpgsql.Tests.SecurityTests.Bug4305_not_Secure(False)", "NPG-20")]
    # The smart-driver stage skips nothing and retries its flaky test.
    assert us.load(write(tmp_path, "m.tsv", us.generate("npgsql-smart", wb))) == []
    assert [r["test_id"] for r in us.load_retry(write(tmp_path, "mr.tsv", us.retry_list("npgsql-smart", wb)))] == [
        "YBNpgsql.Tests.YBFallBackTopologyExtended.checkNodeDownPrimary"]


@pytest.mark.parametrize("tfms,sdk,want", [
    (["net8.0", "net9.0"], 9, "net8.0"),       # Npgsql 9.0.2.x, global.json SDK 9.0.102
    (["net11.0", "net10.0"], 11, "net10.0"),   # Npgsql 11.0.0, SDK 11.0.100
    (["net10.0"], 10, "net10.0"),
    (["net10.0"], 9, None),
    (["netstandard2.0", "$(Tfm)"], 10, None)])
def test_dotnet_tfm_pick(tfms, sdk, want):
    assert dotnet_tfm.pick(tfms, sdk) == want


def test_dotnet_tfm_declared(tmp_path):
    proj = tmp_path / "test" / "P"
    proj.mkdir(parents=True)
    (tmp_path / "test" / "Directory.Build.props").write_text(
        "<Project><PropertyGroup><TargetFrameworks>net11.0;net10.0</TargetFrameworks></PropertyGroup></Project>")
    assert dotnet_tfm.declared(str(proj)) == ["net11.0", "net10.0"]
    (proj / "P.csproj").write_text("<Project><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup></Project>")
    assert dotnet_tfm.declared(str(proj)) == ["net10.0"]
