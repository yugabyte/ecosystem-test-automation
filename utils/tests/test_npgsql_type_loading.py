import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import npgsql_type_loading as t  # noqa: E402

BATCH = "SELECT version();\n\tSELECT ns.nspname, t.elemtypoid\n\tFROM pg_type;"
LOG = """2026-12-29 14:15:32.590 IST [1] LOG:  duration: 1509.429 ms  statement: %s
I1229 14:15:32.598294 84233792 postmaster.c:5082] Started regular backend with pid: 2
2026-12-29 14:15:33.406 IST [2] ERROR:  canceling statement due to user request
2026-12-29 14:15:33.406 IST [2] STATEMENT:  %s
2026-12-29 14:15:34.000 IST [3] LOG:  duration: 800.000 ms  statement: select pg_sleep(0.8)
2026-12-29 14:15:35.000 IST [4] ERROR:  canceling statement due to user request
2026-12-29 14:15:35.000 IST [4] STATEMENT:  SELECT pg_sleep(10)
2026-12-29 14:15:36.000 IST [5] ERROR:  syntax error at or near "x"
2026-12-29 14:15:36.000 IST [5] STATEMENT:  %s
""" % (BATCH, BATCH, BATCH)


def test_find():
    assert t.find(LOG) == [
        ("2026-12-29 14:15:32.590 IST", "1", 1509.429),
        ("2026-12-29 14:15:33.406 IST", "2", None)]


def test_main_without_slow_batches(tmp_path, capsys):
    (tmp_path / "postgresql-1.log").write_text("")
    t.main(str(tmp_path))
    assert capsys.readouterr().out.startswith("0 finished slowly (0 over 1 s), 0 cancelled")
