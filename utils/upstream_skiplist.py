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

    python3 utils/upstream_skiplist.py active <skip_list.tsv> --cm true

The list is tab-separated: test_id, when, reason, crate, test_path. `when` is
`always`, or `cm` for an entry that applies only with Connection Manager on.
crate and test_path are the libtest package and name (empty for rspec).

The retry list is tab-separated: group_id, reason, hint, one row per
match_hints entry of a group whose `when` is `retry`. Its tests are not
skipped; a failure whose error matches a hint is rerun alone, up to twice
(the stage's run-app.sh), and passes as flaky if a rerun passes
(utils/libtest_to_json.py).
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
RULES = {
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
}

COLUMNS = ("test_id", "when", "reason", "crate", "test_path")
RETRY_COLUMNS = ("group_id", "reason", "hint")


def reason(group):
    gid = group["group_id"]
    link = (group.get("ghi_link") or "").strip()
    related = "related" in (group.get("ghi_state") or "")
    if group.get("category") == "New YB bug" and (related or not link):
        # The workbook's issue (if any) is only related; ours is not filed yet.
        return "%s, YB issue pending: %s%s" % (gid, group["title"], " (related: %s)" % link if link else "")
    return "%s: %s%s" % (gid, group["title"], " (%s)" % link if link else "")


def provenance(workbook):
    """The workbook's origin (the baseline run its results come from) and the
    date the workbook was written."""
    key = "generated" if workbook.get("generated") else "run_date"
    return f"origin: {workbook.get('origin', '?')}, {key}: {workbook.get(key) or '?'}"


def names(value, gid):
    # Whole id only: RP-G01 must not match RP-G010.
    return isinstance(value, str) and re.search(r"(?<![\w-])%s(?!\d)" % re.escape(gid), value) is not None


def generate(driver, workbook):
    rules = RULES[driver]
    groups = {g["group_id"]: g for g in workbook.get("failure_groups") or workbook.get("groups")}
    missing = sorted(set(rules) - set(groups))
    if missing:
        sys.exit("groups not in the workbook: %s" % ", ".join(missing))
    rows = []
    for t in workbook["tests"]:
        # Absent from the fork's master and failing in no group on the upgrade
        # branch: nothing to skip. A test new in the upgrade that fails there
        # (group_id_upgrade) is kept, or the upgrade builds go red on it.
        if t.get("yb_result") == "absent" and not t.get("group_id_upgrade"):
            continue
        for gid, (when, columns, why) in sorted(rules.items()):
            if when == "retry":
                continue
            if isinstance(columns, str):
                columns = (columns,)
            if any(names(t.get(c), gid) for c in columns):
                rows.append((t["test_id"], when, why or reason(groups[gid]),
                             t.get("crate", ""), t.get("test_path", "")))
                break
    # libtest --skip is matched against the name in every binary of the run, so
    # a skipped name must not also belong to a test that is not skipped.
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
    groups = {g["group_id"]: g for g in workbook.get("failure_groups") or workbook.get("groups")}
    out = [f"# Generated by utils/upstream_skiplist.py from the {driver} baseline workbook's match_hints"
           f" ({provenance(workbook)}).",
           "# Do not edit by hand; change RULES or the workbook and regenerate.",
           "\t".join(RETRY_COLUMNS)]
    for gid, (when, _, why) in sorted(RULES[driver].items()):
        if when != "retry":
            continue
        if gid not in groups:
            sys.exit("group not in the workbook: %s" % gid)
        hints = split_hints(groups[gid].get("match_hints"))
        if not hints:
            sys.exit("%s has no match_hints to retry on" % gid)
        out += ["\t".join((gid, why or reason(groups[gid]), h)) for h in hints]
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


def retry_group(rows, text):
    """The group of the first retry hint the error matches, or None."""
    for r in rows:
        if hint_match(r["hint"], text):
            return r["group_id"]
    return None


def load_retry(path):
    rows = []
    with open(path) as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#") or line.startswith("group_id\t"):
                continue
            rows.append(dict(zip(RETRY_COLUMNS, line.split("\t"))))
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
