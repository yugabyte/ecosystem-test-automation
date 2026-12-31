"""Run the rspec suite so that a crash of the Ruby process ends one example,
not the suite: when rspec dies, the example it died in is recorded as failed
(crashed), and rspec runs again on the examples that have no result yet.

The crash it exists for: YugabyteDB's bundled libpq (15.12-YB, built with
clang without -fwrapv) overruns its output buffer in PQputCopyEnd after
PQputCopyData filled it past 2 GB, so connection_spec's "rejects to send lots
of COPY data" segfaults the process (workbook group RPG-08). Every example
after it went unrun.

Usage: rspec_resume.py <examples.jsonl> <rspec.log> <rspec command and args...>
The command must load yb_external_server.rb, which writes each finished
example to RSPEC_EXAMPLES_OUT and the one being run to RSPEC_CURRENT_EXAMPLE.
Prints rspec's output; exits 0 if every example passed, else 1."""
import json
import os
import re
import subprocess
import sys
import tempfile

MAX_PASSES = int(os.environ.get("RSPEC_MAX_PASSES", "40"))
BUG = re.compile(r"(?:^|/)(spec/[^:\s]+\.rb):(\d+): \[BUG\] (.*)")


def dry_run(cmd, args):
    """Every example rspec would run: id, file, line, full description."""
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "ids.json")
        env = {**os.environ, "RSPEC_EXAMPLES_OUT": os.path.join(d, "ignored.jsonl")}
        subprocess.run([*cmd, "--dry-run", "--format", "json", "--out", out, *args],
                       env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            with open(out) as f:
                return json.load(f).get("examples") or []
        except (OSError, ValueError):
            return []


def recorded(path):
    got = set()
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    got.add(json.loads(line).get("id"))
                except ValueError:
                    pass
    except OSError:
        pass
    return got


def crashed_example(examples, log_text, current, done):
    """The example the process died in. The [BUG] line names the spec line
    executing, which is the right example even when a thread outlived its own
    example (the per-example timeout moves rspec on and the thread crashes
    later); the last example started is the fallback. Shared examples put one
    spec line in several examples (connection_sync_spec reruns
    connection_spec's): of those, the one started last, else the first without
    a result."""
    m = None
    for m in BUG.finditer(log_text):
        pass
    if m:
        f, line = m.group(1), int(m.group(2))
        here = [e for e in examples if str(e.get("file_path", "")).removeprefix("./") == f
                and int(e.get("line_number") or 0) <= line]
        if here:
            top = max(int(e["line_number"]) for e in here)
            same = [e for e in here if int(e["line_number"]) == top]
            pick = (next((e for e in same if e["id"] == current), None)
                    or next((e for e in same if e["id"] not in done), None) or same[0])
            return pick, m.group(0)
    by_id = {e["id"]: e for e in examples}
    return by_id.get(current), (m.group(0) if m else "")


def crash_text(log_text, rc):
    """The crash report's head: the [BUG] line, Ruby and C backtraces."""
    i = log_text.rfind("[BUG]")
    if i < 0:
        return "rspec exited %s with no crash report" % rc
    head = log_text[max(0, log_text.rfind("\n", 0, i) + 1):]
    keep = [ln for ln in head.splitlines()
            if not re.match(r"^[0-9a-f]{8,}-[0-9a-f]{8,} ", ln)][:80]
    return "\n".join(keep)


def main(argv):
    examples_out, log_path, cmd = argv[1], argv[2], argv[3:]
    # The suite's own args (`spec`, or a narrowed list) end the command.
    split = next((i for i, a in enumerate(cmd) if a.startswith(("spec", "./spec"))), len(cmd))
    base, args = cmd[:split], cmd[split:] or ["spec"]
    examples = dry_run(base, args)
    current = os.path.join(os.path.dirname(os.path.abspath(examples_out)), "current_example")
    env = {**os.environ, "RSPEC_EXAMPLES_OUT": examples_out, "RSPEC_CURRENT_EXAMPLE": current}
    run_args, crashes, rc_all = args, 0, 0
    with open(log_path, "a") as log:
        for n in range(MAX_PASSES):
            if os.path.exists(current):
                os.remove(current)
            start = log.tell()
            log.write("\n=== rspec pass %d (%s) ===\n" % (n + 1, "full suite" if n == 0 else
                                                       "%d remaining examples" % len(run_args)))
            log.flush()
            rc = subprocess.run([*base, "--order", "defined", *run_args], env=env,
                                stdout=log, stderr=subprocess.STDOUT).returncode
            log.flush()
            with open(log_path, errors="replace") as f:
                f.seek(start)
                text = f.read()
            rc_all = rc_all or rc
            if rc in (0, 1) and "[BUG]" not in text:
                break
            crashes += 1
            # The dead process's TcpGate child would keep its ports for the next pass.
            subprocess.run(["pkill", "-f", os.path.join(os.getcwd(), "spec/helpers/tcp_gate_switcher_process.rb")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                with open(current) as f:
                    cur = f.read().strip()
            except OSError:
                cur = ""
            done = recorded(examples_out)
            ex, bug = crashed_example(examples, text, cur, done)
            if ex and ex["id"] not in done:
                with open(examples_out, "a") as f:
                    f.write(json.dumps({
                        "file_path": ex.get("file_path"), "description": ex.get("full_description"),
                        "id": ex["id"], "location": "%s:%s" % (ex.get("file_path"), ex.get("line_number")),
                        "status": "failed", "crashed": True,
                        "error": ("CRASHED: the Ruby process died in this example (rspec exit %s); "
                                  "the suite went on in a new process.\n%s" % (rc, crash_text(text, rc)))[:6000],
                    }) + "\n")
                done.add(ex["id"])
            elif not ex:
                print("rspec_resume: crash not attributable to an example: %s" % (bug or rc),
                      file=sys.stderr)
            left = [e["id"] for e in examples if e["id"] not in done]
            if not left:
                break
            if left == run_args:
                # No progress: nothing ran and nothing could be blamed.
                with open(examples_out, "a") as f:
                    for e in examples:
                        if e["id"] in left:
                            f.write(json.dumps({
                                "file_path": e.get("file_path"), "description": e.get("full_description"),
                                "id": e["id"], "status": "failed",
                                "error": "NOT RUN: rspec kept crashing before this example (%s)" % bug,
                            }) + "\n")
                break
            run_args = left
    with open(log_path, errors="replace") as f:
        sys.stdout.write("".join(ln for ln in f if not re.match(r"^[0-9a-f]{8,}-[0-9a-f]{8,} ", ln)))
    print("rspec_resume: %d example(s) in the suite, %d crash(es) survived" % (len(examples), crashes))
    return 0 if rc_all == 0 and crashes == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
