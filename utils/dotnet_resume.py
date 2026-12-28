"""Run an NUnit test project with `dotnet test` so that every selected test
gets a result, even when one crashes or hangs the test host.

Usage:
  python3 dotnet_resume.py --out <dir> --name <run> --where '<NUnit where>' \
      [--workers 1] [--hang-timeout 10m] [--no-isolate] [--each REGEX] -- dotnet test <args>

The tests are selected with an NUnit where-expression in a runsettings file,
because vstest's --filter cannot match names that contain quotes or
parentheses. Each attempt writes <out>/<run>.<n>.trx and <out>/<run>.<n>.log.

When vstest reports the run aborted (the test host crashed, or
--blame-hang-timeout killed it), the tests that have no result yet are run
again one fixture at a time, and the tests of a fixture that aborts again one
at a time. A test that aborts alone is recorded in <out>/<run>.crashed.jsonl
(trx_to_json.py reports it FAILED); the others get their results. vstest's
blame sequence file cannot be used to find the test instead: it is not
written when the test host dies from Environment.FailFast or a native crash.
With --no-isolate (a retry of one test) an abort is recorded as is.

With --source, tests marked [Explicit] in the C# files under that folder are
left out of those reruns: NUnit runs an explicit test that is selected by
name, which the first run (by class) never does.

With --each, every listed test whose full name matches REGEX (and the where
expression) runs in a test host of its own, for tests that leak process state
into the next one (static pools and load counters in the fork's YB* tests).

Exit status: 0 when no test failed or aborted, 1 otherwise. The report
(trx_to_json.py) decides the stage result.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trx_to_json  # noqa: E402

ABORTED = re.compile(r"Test Run Aborted|The active test run was aborted|Test host process crashed")
HUNG = re.compile(r"hang|did not complete within|exceeded the configured timeout", re.I)


def where_literal(name):
    """An NUnit where-expression string literal for name."""
    return '"%s"' % re.sub(r'([\\"])', r"\\\1", name)


def not_names(names):
    return " and ".join("test != %s" % where_literal(n) for n in sorted(names))


def any_name(names):
    return "(%s)" % " or ".join("test == %s" % where_literal(n) for n in sorted(names))


def runsettings(path, where, workers, display=None):
    with open(path, "w") as f:
        f.write("<RunSettings><NUnit><NumberOfTestWorkers>%d</NumberOfTestWorkers><Where>%s</Where>%s"
                "</NUnit></RunSettings>\n" % (workers, escape(where),
                                              "<DisplayName>%s</DisplayName>" % display if display else ""))


EXPLICIT = re.compile(r"\bExplicit\b(?=\s*[(,\]])")
FIXTURE = re.compile(r"(?:[a-z]+\s+)*class\s+(\w+)")
METHOD = re.compile(r"\s*(?:public|internal|protected|private)\b[^(=]*?(\w+)\s*(?:<[^<>()]*>)?\s*\(")


def explicit_tests(source):
    """The [Explicit] tests declared under source: (class names, {(class, method)})."""
    classes, methods = set(), set()
    for folder, _, files in os.walk(source):
        for file in files:
            if not file.endswith(".cs"):
                continue
            with open(os.path.join(folder, file), encoding="utf-8-sig", errors="replace") as f:
                lines = f.read().splitlines()
            current, pending = None, False
            for line in lines:
                if line.lstrip().startswith("//"):
                    continue
                if line.lstrip().startswith("[") and EXPLICIT.search(line):
                    pending = True
                fixture = FIXTURE.match(line)  # top-level classes only: a nested one holds no tests
                method = METHOD.match(line)
                if fixture:
                    current = fixture.group(1)
                    if pending:
                        classes.add(current)
                elif method and pending:
                    methods.add((current, method.group(1)))
                if fixture or method:
                    pending = False
    return classes, methods


def is_explicit(name, classes, methods):
    fixture = trx_to_json.fixture_of(name)
    cls = re.split(r"[(<]", fixture)[0].rsplit(".", 1)[-1]
    method = re.split(r"[(<]", name[len(fixture) + 1:])[0]
    return cls in classes or (cls, method) in methods


class Runner:
    def __init__(self, args, cmd):
        self.args, self.cmd, self.n = args, cmd, 0
        self.out = os.path.abspath(args.out)
        self.results = {}
        self.crashed = []
        self.failed = False

    def attempt(self, where):
        """One dotnet test run; returns (aborted, log text, names with a result)."""
        self.n += 1
        stem = os.path.join(self.out, "%s.%d" % (self.args.name, self.n))
        runsettings(stem + ".runsettings", where, self.args.workers)
        with open(stem + ".log", "w") as f:
            rc = subprocess.call(self.cmd + ["--settings", stem + ".runsettings",
                                             "--logger", "trx;LogFileName=%s.trx" % stem,
                                             "--results-directory", stem + ".results",
                                             "--blame-hang-timeout", self.args.hang_timeout],
                                 stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT)
        with open(stem + ".log", errors="replace") as f:
            text = f.read()
        for line in text.splitlines():
            if re.match(r"\s*(Failed|Passed)! ", line) or ABORTED.search(line):
                print("[%s.%d] %s" % (self.args.name, self.n, line.strip()))
        try:
            got = trx_to_json.parse(stem + ".trx")
        except (OSError, ET.ParseError):
            got = {}
        self.results.update(got)
        aborted = bool(ABORTED.search(text))
        if rc != 0 and not aborted:
            self.failed = True
        return aborted, text, set(got)

    def listed(self):
        """Every test of the project by full name (discovery ignores Where)."""
        path = os.path.join(self.out, "%s.list.runsettings" % self.args.name)
        runsettings(path, "true", 1, display="FullName")
        text = subprocess.run(self.cmd + ["--settings", path, "--list-tests"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout
        lines = text.splitlines()
        start = next((i for i, l in enumerate(lines) if "The following Tests are available" in l), None)
        return [] if start is None else [l.strip() for l in lines[start + 1:] if l.startswith("    ")]

    def crash(self, name, text):
        reason = ("hung (killed after %s)" % self.args.hang_timeout if HUNG.search(text)
                  else "crashed the test host")
        print("%s: %s %s" % (self.args.name, name, reason))
        self.crashed.append({"name": name, "reason": reason, "log": "%s.%d.log" % (self.args.name, self.n)})
        self.failed = True

    def run(self):
        base = self.args.where
        if self.args.each:
            for t in self.listed():
                if re.search(self.args.each, t):
                    aborted, text, _ = self.attempt("(%s) and test == %s" % (base, where_literal(t)))
                    if aborted:
                        self.crash(t, text)
            return
        aborted, text, _ = self.attempt(base)
        if not aborted:
            return
        if self.args.no_isolate:
            self.crash("%s (whole run)" % self.args.name, text)
            return
        print("%s: the run aborted; running the tests without a result one fixture at a time" % self.args.name)
        fixtures = {}
        explicit = explicit_tests(self.args.source) if self.args.source else (set(), set())
        for t in self.listed():
            if t not in self.results and is_explicit(t, *explicit):
                print("%s: not rerunning %s, an [Explicit] test" % (self.args.name, t))
            elif t not in self.results:
                fixtures.setdefault(trx_to_json.fixture_of(t), []).append(t)
        for fixture, names in sorted(fixtures.items()):
            aborted, text, _ = self.attempt("(%s) and %s" % (base, any_name(names)))
            if not aborted:
                continue
            for t in names:
                if t in self.results:
                    continue
                aborted, text, _ = self.attempt("(%s) and test == %s" % (base, where_literal(t)))
                if aborted:
                    self.crash(t, text)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--where", required=True)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--hang-timeout", default="10m")
    p.add_argument("--no-isolate", action="store_true", help="record an abort without isolating the test")
    p.add_argument("--source", help="the tests' source folder, to leave [Explicit] tests out of reruns")
    p.add_argument("--each", help="run each listed test matching this regex alone")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    args = p.parse_args()
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        p.error("no dotnet test command")
    os.makedirs(args.out, exist_ok=True)
    r = Runner(args, cmd)
    r.run()
    with open(os.path.join(r.out, "%s.crashed.jsonl" % args.name), "w") as f:
        for c in r.crashed:
            f.write(json.dumps(c) + "\n")
    failed = r.failed or any(x["result"] == "FAILED" for x in r.results.values())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
