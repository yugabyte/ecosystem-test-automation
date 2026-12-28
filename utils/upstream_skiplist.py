"""Skip and retry lists for the upstream-test stages: generate them from a
baseline workbook, print the skip entries that apply to a run, and match a
test's error against the retry list.

The workbooks are the driver-upgrade-agent's upstream-test baselines
(data/upstream-baselines/<driver>.json in that repo). Each failure group has a
verdict; RULES below says which groups a stage skips. Regenerate the list when
the workbook changes, rather than editing it by hand:

    python3 utils/upstream_skiplist.py generate rust-postgres <workbook.json> \
        > rust-postgres-upstream/skip_list.tsv

    python3 utils/upstream_skiplist.py retry rust-postgres <workbook.json> \
        > rust-postgres-upstream/retry_list.tsv

    python3 utils/upstream_skiplist.py generate npgsql <workbook.json> \
        > npgsql-upstream/skip_list.tsv

    python3 utils/upstream_skiplist.py retry npgsql <workbook.json> \
        > npgsql-upstream/retry_list.tsv

    python3 utils/upstream_skiplist.py generate npgsql-smart <workbook.json> \
        > npgsql/skip_list.tsv

    python3 utils/upstream_skiplist.py retry npgsql-smart <workbook.json> \
        > npgsql/retry_list.tsv

    python3 utils/upstream_skiplist.py generate ruby-pg <workbook.json> \
        > ruby-pg-upstream/skip_list.tsv

    python3 utils/upstream_skiplist.py retry ruby-pg <workbook.json> \
        > ruby-pg-upstream/retry_list.tsv

    python3 utils/upstream_skiplist.py active <skip_list.tsv> --cm true

The list is tab-separated: test_id, when, reason, crate, test_path. `when` is
`always`, or `cm` for an entry that applies only with Connection Manager on.
crate and test_path are the libtest package and name (empty for rspec and
nunit, whose stages exclude tests by test_id; rspec's is
`<spec file>::<full description>`).

The retry list's tests are not skipped; a failure on it is rerun alone, up to
twice (the stage's run-app.sh or retry.py), and passes as flaky if a rerun
passes (utils/libtest_to_json.py, utils/trx_to_json.py, utils/rspec_to_json.py).
Its rows depend on the driver's ID_STYLE:
- libtest: group_id, reason, hint; one row per match_hints entry of a retry
  group, and a failure is retried when its error matches a hint (RP-G01 can
  hit any test that follows one using temp objects).
- rspec, nunit: test_id, group_id, reason; one row per test of a retry group,
  and a failure is retried when it is one of them. ruby-pg's match_hints
  describe the failures of the workbook's first, flag-off run (e.g.
  "LISTEN/NOTIFY is disabled"), not the timing failures that remain, so they
  cannot select them.
The header row names the columns; load_retry reads either.
"""
import argparse
import json
import re
import sys

# Per driver: group id -> (when, columns, reason). when is `always`, `cm`
# (skip only with Connection Manager on) or `retry` (not skipped; see the
# retry list above, which takes the group's match_hints). A group's tests are the
# workbook rows where any of `columns` (one name or a tuple) names it; rows
# absent from master (yb_result "absent") are left out unless they fail on the
# upgrade branch (group_id_upgrade). reason
# overrides the generated one.
# rust-postgres: the stage tests the fork's master, so its columns are the
# workbook's master results (group_id). RP-G05 is recorded only for the
# upgrade branch, where the expired certificate (RP-G09) no longer hides it.
# ruby-pg: the stage tests the fork's master (the workbook's group_id column).
# A group may have several rules, each with a row filter `where` (column ->
# value, case-insensitive): RPG-01's rows marked flaky are retried, the two
# that failed in every run are skipped. RPG-06 (':' in YSQL's socket
# directory) passes with CM off, as run-app.sh gives the specs a link without
# ':'; with CM on there is no Unix socket on 5433. RPG-09..RPG-14 are fork bugs a driver
# change fixes, so they are not listed and fail the stage until it lands.
# Every skipped ruby-pg group cites its evidence (EVIDENCE below); the ones
# that are not DB-side have their reason here instead of a GHI.
RULES = {
    "ruby-pg": {
        "RPG-01": [("always", "group_id", None, {"flaky": "no"}),
                   ("retry", "group_id", None, {"flaky": "yes"})],
        "RPG-03": ("always", "group_id", None),
        "RPG-04": ("always", "group_id", None),
        "RPG-05": ("always", "group_id",
                   "RPG-05: Spec in ruby-pg 1.5.6 assumes its own connection is the only pg_stat_activity"
                   " row with its usename and application_name; upstream relaxed it in 1.5.7 (acb7fae)."
                   " The YB ASH worker labels itself the way PG background and parallel workers can."),
        "RPG-06": ("cm", "group_id",
                   "RPG-06: With Connection Manager on, the spec's Unix-socket connection to port 5433"
                   " is refused: Connection Manager serves 5433 over TCP. With it off the stage's socket"
                   " link without ':' makes the spec pass."),
        # No primary key, so YB's row order is random per run: retries fail
        # about 1 in 8 (2026-12-21), so it is skipped.
        "RPG-07": ("always", "group_id", None),
        # Crashes the Ruby process (YB libpq); rspec_resume.py survives it when
        # skip-listed tests run.
        "RPG-08": ("always", "group_id", None),
        # Only the :ipv6 specs (expected "fail (RPG-15)"); the group's other
        # loopback specs pass with the stage's server on 127.0.0.1.
        "RPG-15": ("always", "group_id",
                   "RPG-15: Jenkins agents resolve localhost to ::1 and 127.0.0.1, so spec/helpers.rb runs the"
                   " :ipv6 specs; the stage's server listens on 127.0.0.1 only, so ::1 is refused. Not DB-side.",
                   {"expected": "fail (RPG-15)"}),
        "RPG-16": ("always", "group_id",
                   "RPG-16: Spec starts a second server ('stopping') and stops it mid-query; the stage's"
                   " yb_external_server.rb provides only the main server and the read-only one. Not DB-side."),
        "RPG-18": ("always", "group_id",
                   "RPG-18: Client-side bug in ruby-pg 1.5.6 class-level escape after set_client_encoding;"
                   " fails on vanilla PG with vanilla libpq; fixed upstream after 1.5.6."),
        "RPG-19": ("always", "group_id",
                   "RPG-19: Timeouts in ruby-pg 1.5.6's TcpGateScheduler test helper; same on vanilla PG;"
                   " fixed upstream (ba6da79/c79eb6f, 1.7.1)."),
        "RPG-20": ("retry", "group_id", None),
        "RPG-21": ("cm", "group_id", None),
        "RPG-22": ("always", "group_id",
                   "network canary: compares against postgres master's latest commit; not a driver or DB test"),
        "RPG-23": ("cm", "group_id",
                   "by-design CM difference: duplicate Parse overwrites instead of 42P05 (GHI #30543)"),
        "RPG-24": ("always", "group_id",
                   "RPG-24: spec/helpers.rb connects as $USER, the superuser of the server it would initdb;"
                   " the stage's YB has no role for the agents' user ('jenkins'). Not DB-side."),
    },
    "rust-postgres": {
        # Order-dependent: which test hits it changes with the tests before it
        # (any of ~66 tests that create temp objects), so it is retried alone
        # rather than skipped, which keeps the suite's coverage.
        "RP-G01": ("retry", ("group_id", "group_id_upgrade", "group_id_tuned", "flaky", "notes"),
                   "RP-G01 YB temp-namespace bug, GHI pending"),
        # A session's first CREATE scans pg_class for used relfilenodes; a catalog
        # write committed inside that read's uncertainty window (e.g. the previous
        # test's session dropping its temp objects on exit) fails it with 40001.
        # Timing-dependent, so retried like RP-G01.
        "RP-G12": ("retry", ("group_id", "group_id_upgrade", "group_id_tuned", "flaky", "notes"),
                   "RP-G12 YB read restart on a catalog read (yugabyte-db#15262)"),
        # Self-notifications arrive after ReadyForQuery (documented async delivery).
        "RP-G03": ("always", "group_id_tuned", None),
        "RP-G04": ("always", "group_id", None),
        # With CM off the stage sets ysql_enable_scram_channel_binding instead.
        "RP-G05": ("cm", "group_id_upgrade", None),
        # New in upstream 0.7.18/0.7.19, so recorded only for the upgrade branch.
        # test::is_closed checks within ~1 ms of pg_terminate_backend(); YB's
        # backend exits ~6 ms later.
        "RP-G06": ("always", "group_id_upgrade", None),
        # test::direct (sslnegotiation=direct) needs a PostgreSQL 17+ server.
        "RP-G07": ("always", "group_id_upgrade", None),
    },
    # npgsql: the npgsql-upstream stage (upstream's suites; NPG-NN groups) of the
    # fork's 9.0.2.x. NPG-07 (row order) and NPG-18 (timing) are skipped, not
    # retried: they fail alone as often as in the suite.
    "npgsql": {
        # Test bugs in the fork, fixed on its fix-upstream-test-failures branch;
        # drop this rule once that merges into 9.0.2.x.
        "NPG-01": ("always", "group_id", None),
        **{g: ("always", "group_id", None) for g in (
            "NPG-02", "NPG-03", "NPG-04", "NPG-05", "NPG-06", "NPG-07", "NPG-08", "NPG-09", "NPG-10",
            "NPG-11", "NPG-12", "NPG-13", "NPG-17", "NPG-18")},
        # Connection Manager only.
        **{g: ("cm", "group_id", None) for g in ("NPG-14", "NPG-15", "NPG-16")},
        # Read restart error seen once; rerun alone.
        "NPG-19": ("retry", "group_id", None),
        # Command-timeout cancel acknowledged too late, once on Jenkins; rerun alone.
        "NPG-20": ("retry", "group_id", None),
    },
    # npgsql-smart: the npgsql stage (the fork's YB* tests and the C# example).
    # Its other groups (NPG-SNN) are fixed in the stage, the fork or
    # driver-examples; none skips a test.
    "npgsql-smart": {
        # Its only seed host is the node it stops; rerun alone.
        "NPG-S05": ("retry", "group_id", None),
    },
}

# How a driver's tests are named and retried: libtest (crate and test path,
# retried by error hint) or rspec/nunit (test_id only, retried by test_id).
ID_STYLE = {"rust-postgres": "libtest", "ruby-pg": "rspec", "npgsql": "nunit", "npgsql-smart": "nunit"}

# Drivers whose skip entries must show why the test cannot pass on YB: a GHI
# (not one that is only related), the docs that describe the behaviour, an
# explicit not-DB-side reason in RULES, or an issue still to file (ghi_state
# "needs ticket"). Their generated reasons cite the docs link when there is
# no GHI. rust-postgres's list predates the rule.
EVIDENCE = {"ruby-pg"}

COLUMNS = ("test_id", "when", "reason", "crate", "test_path")
RETRY_COLUMNS = ("group_id", "reason", "hint")
RSPEC_RETRY_COLUMNS = ("test_id", "group_id", "reason")


def rules(driver):
    """(group_id, when, columns, reason, where) per rule, by group_id."""
    out = []
    for gid, value in sorted(RULES[driver].items()):
        for rule in (value if isinstance(value, list) else [value]):
            when, columns, why = rule[:3]
            where = rule[3] if len(rule) > 3 else {}
            out.append((gid, when, (columns,) if isinstance(columns, str) else columns, why, where))
    return out


def selects(t, gid, columns, where):
    """Whether workbook row t is one of the rule's tests."""
    return (any(names(t.get(c), gid) for c in columns)
            and all(str(t.get(k) or "").strip().lower() == v.lower() for k, v in where.items()))


def docs_url(group):
    """The docs link's URL, without the quote the workbook keeps after it."""
    return ((group.get("docs_link") or "").split() or [""])[0]


def evidence(group, why):
    """What a skipped group cites, or None (EVIDENCE)."""
    link = (group.get("ghi_link") or "").strip()
    if why:
        return "reason"
    if link and "related" not in (group.get("ghi_state") or ""):
        return "ghi"
    if docs_url(group):
        return "docs"
    if "needs ticket" in (group.get("ghi_state") or ""):
        return "needs ticket"
    return None


def reason(group, cite_docs=False):
    gid = group["group_id"]
    link = (group.get("ghi_link") or "").strip()
    related = "related" in (group.get("ghi_state") or "")
    if cite_docs and docs_url(group) and (related or not link):
        return "%s: %s (docs: %s%s)" % (gid, group["title"], docs_url(group),
                                        "; related: %s" % link if link else "")
    if (group.get("category") or "").startswith("New YB bug") and (related or not link):
        # The workbook's issue (if any) is only related; ours is not filed yet.
        return "%s, YB issue pending: %s%s" % (gid, group["title"], " (related: %s)" % link if link else "")
    if related and link:
        return "%s: %s (related: %s)" % (gid, group["title"], link)
    return "%s: %s%s" % (gid, group["title"], " (%s)" % link if link else "")


def provenance(workbook):
    """The workbook's origin (the baseline run its results come from) and the
    date the workbook was written."""
    key = "generated" if workbook.get("generated") else "run_date"
    return f"origin: {workbook.get('origin', '?')}, {key}: {workbook.get(key) or '?'}"


def names(value, gid):
    # Whole id only: RP-G01 must not match RP-G010.
    return isinstance(value, str) and re.search(r"(?<![\w-])%s(?!\d)" % re.escape(gid), value) is not None


def workbook_groups(driver, workbook):
    groups = {g["group_id"]: g for g in workbook.get("failure_groups") or workbook.get("groups")}
    missing = sorted(set(RULES[driver]) - set(groups))
    if missing:
        sys.exit("groups not in the workbook: %s" % ", ".join(missing))
    return groups


def generate(driver, workbook):
    groups = workbook_groups(driver, workbook)
    cite = driver in EVIDENCE
    if cite:
        bare = sorted({gid for gid, when, _, why, _ in rules(driver)
                       if when != "retry" and not evidence(groups[gid], why)})
        if bare:
            sys.exit("skipped without a GHI, docs link or reason: %s" % ", ".join(bare))
    rows = []
    for t in workbook["tests"]:
        # Absent from the fork's master and failing in no group on the upgrade
        # branch: nothing to skip. A test new in the upgrade that fails there
        # (group_id_upgrade) is kept, or the upgrade builds go red on it.
        if t.get("yb_result") == "absent" and not t.get("group_id_upgrade"):
            continue
        for gid, when, columns, why, where in rules(driver):
            if when != "retry" and selects(t, gid, columns, where):
                rows.append((t["test_id"], when, why or reason(groups[gid], cite),
                             t.get("crate", ""), t.get("test_path", "")))
                break
    if any("\t" in r[0] or "\n" in r[0] for r in rows):
        sys.exit("a test_id has a tab or newline")
    # libtest --skip is matched against the name in every binary of the run, so
    # a skipped name must not also belong to a test that is not skipped. rspec
    # and nunit exclude by test_id, which names one test.
    skipped = {(r[3], r[4]) for r in rows}
    clash = sorted({t["test_id"] for t in workbook["tests"]
                    if t.get("test_path") and (t.get("crate"), t["test_path"]) not in skipped
                    and t["test_path"] in {r[4] for r in rows}})
    if clash:
        sys.exit("skip names also match tests that are not skipped: %s" % ", ".join(clash))
    out = [f"# Generated by utils/upstream_skiplist.py from the {driver} baseline workbook"
           f" ({provenance(workbook)}).",
           "# Do not edit by hand; change RULES or the workbook and regenerate.",
           "\t".join(COLUMNS)]
    out += ["\t".join(r) for r in sorted(rows)]
    return "\n".join(out) + "\n"


def retry_list(driver, workbook):
    if ID_STYLE.get(driver) in ("rspec", "nunit"):
        return rspec_retry_list(driver, workbook)
    groups = {g["group_id"]: g for g in workbook.get("failure_groups") or workbook.get("groups")}
    out = [f"# Generated by utils/upstream_skiplist.py from the {driver} baseline workbook's match_hints"
           f" ({provenance(workbook)}).",
           "# Do not edit by hand; change RULES or the workbook and regenerate.",
           "\t".join(RETRY_COLUMNS)]
    for gid, when, _, why, _ in rules(driver):
        if when != "retry":
            continue
        if gid not in groups:
            sys.exit("group not in the workbook: %s" % gid)
        hints = split_hints(groups[gid].get("match_hints"))
        if not hints:
            sys.exit("%s has no match_hints to retry on" % gid)
        out += ["\t".join((gid, why or reason(groups[gid]), h)) for h in hints]
    return "\n".join(out) + "\n"


def rspec_retry_list(driver, workbook):
    groups = workbook_groups(driver, workbook)
    rows = []
    for t in workbook["tests"]:
        if t.get("yb_result") == "absent":
            continue
        matched = [(gid, when, why) for gid, when, columns, why, where in rules(driver)
                   if selects(t, gid, columns, where)]
        # A skipped test is not run, so it is not retried either.
        if any(when != "retry" for _, when, _ in matched):
            continue
        for gid, _, why in matched[:1]:
            rows.append((t["test_id"], gid, why or reason(groups[gid], driver in EVIDENCE)))
    for gid, when, *_ in rules(driver):
        if when == "retry" and not any(r[1] == gid for r in rows):
            sys.exit("%s has no tests to retry" % gid)
    out = [f"# Generated by utils/upstream_skiplist.py from the {driver} baseline workbook's retry groups"
           f" ({provenance(workbook)}).",
           "# Do not edit by hand; change RULES or the workbook and regenerate.",
           "\t".join(RSPEC_RETRY_COLUMNS)]
    out += ["\t".join(r) for r in sorted(rows)]
    return "\n".join(out) + "\n"


def split_hints(raw):
    # As the driver-upgrade-agent reads them (baselines.hints): one per line,
    # or separated by `; ` or ` || `.
    return [h.strip() for h in re.split(r"\n|;(?=\s|$)|\s\|\|\s", str(raw or "")) if h.strip()]


def hint_match(hint, text):
    """How a match_hints entry is read. The driver-upgrade-agent reads the
    workbook the same way (baselines.hint_match); change both together.

    - `/re/` is a regular expression as written.
    - A bare hint matches as a substring, or as a regular expression read
      twice: as written (ruby-pg groups with `(a|b)`), and with its unescaped
      parentheses literal (rust-postgres writes `SqlState(E42704)`).
    - Case is ignored, `.` spans lines (a panic's location and its message are
      on separate lines), and whitespace around `.*` is optional.
    - The text is tried as given and with Rust's Debug escaping of quotes
      (`type \\"mood\\"`) undone."""
    slashed = len(hint) > 2 and hint.startswith("/") and hint.endswith("/")
    rx = hint[1:-1] if slashed else hint
    texts = (text, text.replace('\\"', '"'))
    if not slashed and any(hint.lower() in t.lower() for t in texts):
        return True
    patterns = [rx] if slashed else [p for r in (rx, re.sub(r"(?<!\\)([()])", r"\\\1", rx))
                                     for p in (r, re.sub(r"\s*\.\*\s*", ".*", r))]
    for pattern in dict.fromkeys(patterns):
        try:
            if any(re.search(pattern, t, re.I | re.S) for t in texts):
                return True
        except re.error:
            continue
    return False


def retry_group(rows, text, test_id=None):
    """The group of the first retry row that takes this failure, or None: a
    hint the error matches, or (rspec, nunit) the test's own test_id."""
    for r in rows:
        if r.get("hint") and hint_match(r["hint"], text):
            return r["group_id"]
        if r.get("test_id") and test_id is not None and r["test_id"] == test_id:
            return r["group_id"]
    return None


def load_retry(path):
    """The retry list's rows as dicts, with the columns its header names
    (RETRY_COLUMNS if it has none)."""
    rows = []
    columns = RETRY_COLUMNS
    with open(path) as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            if line.startswith("group_id\t") or line.startswith("test_id\t"):
                columns = tuple(line.split("\t"))
                continue
            rows.append(dict(zip(columns, line.split("\t"))))
    return rows


def load(path):
    rows = []
    with open(path) as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#") or line.startswith("test_id\t"):
                continue
            rows.append(dict(zip(COLUMNS, line.split("\t"))))
    return rows


def active(rows, cm):
    """Entries that apply to this run."""
    return [r for r in rows if r["when"] == "always" or (r["when"] == "cm" and cm)]


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd")
    g = sub.add_parser("generate")
    g.add_argument("driver", choices=sorted(RULES))
    g.add_argument("workbook")
    r = sub.add_parser("retry")
    r.add_argument("driver", choices=sorted(RULES))
    r.add_argument("workbook")
    a = sub.add_parser("active", help="print crate<TAB>test_path<TAB>test_id of the entries that apply")
    a.add_argument("skip_list")
    a.add_argument("--cm", default="false")
    args = p.parse_args()
    if args.cmd == "generate":
        with open(args.workbook) as f:
            sys.stdout.write(generate(args.driver, json.load(f)))
    elif args.cmd == "retry":
        with open(args.workbook) as f:
            sys.stdout.write(retry_list(args.driver, json.load(f)))
    elif args.cmd == "active":
        for r in active(load(args.skip_list), args.cm.lower() == "true"):
            print("\t".join((r["crate"], r["test_path"], r["test_id"])))
    else:
        p.error("generate, retry or active")


if __name__ == "__main__":
    main()
