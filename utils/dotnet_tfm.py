"""Print the target framework to test a .NET project on: the lowest netN.0 the
project targets that the SDK resolved for it (its checkout's global.json) can
build. The lowest keeps a branch on the framework its earlier runs used
(net8.0 on 9.0.2.x, as upstream CI tests it) and lands on an LTS.

Usage: python3 dotnet_tfm.py <project dir>

The project's TargetFramework(s) come from its .csproj, else from the nearest
Directory.Build.props above it. Exits 1 if none of them can be built.
"""
import glob
import os
import re
import subprocess
import sys

TFM_RE = re.compile(r"<TargetFrameworks?>([^<]*)</TargetFrameworks?>")
NET_RE = re.compile(r"^net(\d+)\.0$")


def declared(project_dir):
    """The TargetFramework(s) of the project in project_dir, [] if none found."""
    candidates = sorted(glob.glob(os.path.join(project_dir, "*.csproj")))
    d = os.path.abspath(project_dir)
    while True:
        candidates.append(os.path.join(d, "Directory.Build.props"))
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    for path in candidates:
        if not os.path.isfile(path):
            continue
        m = TFM_RE.search(open(path, encoding="utf-8-sig").read())
        if m:
            return [t.strip() for t in m.group(1).split(";") if t.strip()]
    return []


def pick(tfms, sdk_major):
    """The lowest netN.0 in tfms with N <= sdk_major, or None."""
    ok = [(int(m.group(1)), t) for t in tfms for m in [NET_RE.match(t)] if m and int(m.group(1)) <= sdk_major]
    return min(ok)[1] if ok else None


def main():
    project_dir = sys.argv[1]
    tfms = declared(project_dir)
    # Run in the project so global.json decides which SDK answers.
    r = subprocess.run(["dotnet", "--version"], cwd=project_dir, capture_output=True, text=True)
    if r.returncode:
        sys.exit("dotnet --version in %s failed:\n%s%s" % (project_dir, r.stdout, r.stderr))
    sdk = r.stdout.strip()
    tfm = pick(tfms, int(sdk.split(".")[0]))
    if not tfm:
        sys.exit("%s targets %s; SDK %s builds none of them" % (project_dir, ";".join(tfms) or "nothing", sdk))
    print(tfm)


if __name__ == "__main__":
    main()
