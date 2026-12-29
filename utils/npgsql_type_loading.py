"""Prints the Npgsql type-loading batches a YSQL server was slow to answer.

    npgsql_type_loading.py <postgres log folder>

Reads the postgresql-*.log files of a server that ran with
log_min_duration_statement. Npgsql sends "SELECT version();" and its type
queries as one batch; the server logs the batch with its duration, or, if the
client cancelled it, as the statement of the "canceling statement" error.
"""
import glob
import os
import re
import sys

ENTRY = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ \S+) \[(\d+)\] (\w+):  (.*)", re.S)
DURATION = re.compile(r"duration: ([\d.]+) ms  statement: (.*)", re.S)


def entries(text):
    """The log's entries; an entry's further lines start with a tab."""
    for block in re.split(r"\n(?!\t)", text):
        m = ENTRY.match(block)
        if m:
            yield m.groups()


def is_type_loading(statement):
    return statement.lstrip().startswith("SELECT version();") and "elemtypoid" in statement


def find(text):
    """[(time, pid, ms)] of the slow batches; ms is None for a cancelled one."""
    found, cancelled = [], {}
    for time, pid, level, message in entries(text):
        if level == "ERROR":
            cancelled[pid] = time if message.startswith("canceling statement") else None
        elif level == "STATEMENT":
            if cancelled.pop(pid, None) and is_type_loading(message):
                found.append((time, pid, None))
        elif level == "LOG":
            m = DURATION.match(message)
            if m and is_type_loading(m.group(2)):
                found.append((time, pid, float(m.group(1))))
    return found


def main(folder):
    found = []
    for path in sorted(glob.glob(os.path.join(folder, "**", "postgresql*"), recursive=True)):
        with open(path, encoding="utf-8", errors="replace") as f:
            found += find(f.read())
    done = sorted((x for x in found if x[2] is not None), key=lambda x: -x[2])
    cancelled = [x for x in found if x[2] is None]
    print("%d finished slowly (%d over 1 s), %d cancelled by the client while still running" % (
        len(done), sum(x[2] > 1000 for x in done), len(cancelled)))
    for time, pid, ms in done[:20]:
        print("%s [%s] %.0f ms" % (time, pid, ms))
    for time, pid, _ in cancelled[:20]:
        print("%s [%s] cancelled while running" % (time, pid))


if __name__ == "__main__":
    main(sys.argv[1])
