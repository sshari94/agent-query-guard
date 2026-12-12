"""The closed loop in one screen: detect a runaway query, propose a fix, approve it, carry it out.

Run: pip install "agent-query-guard[duckdb]" && python examples/supervisor_demo.py [--ask]
With --ask you approve each proposal on the terminal; without it a policy supervisor decides.
"""
import sys

import duckdb

from query_guard import Policy, QueryGuard
from query_guard.supervisor import JoinGraph, PolicyApprover, Supervisor, console_approver

con = duckdb.connect()
con.execute("CREATE TABLE lots AS SELECT range AS lot_id, range % 9 AS supplier_id FROM range(5000)")
con.execute("CREATE TABLE units AS SELECT range AS unit_id, range % 5000 AS lot_id, range % 3 AS site_id, "
            "TIMESTAMP '2026-01-01' + to_seconds(range * 10) AS created_ts FROM range(1000000)")
con.execute("CREATE TABLE tests AS SELECT range AS test_id, range % 1000000 AS unit_id, random() AS measure, "
            "TIMESTAMP '2026-01-01' + to_seconds(range * 5) AS ts FROM range(2000000)")

graph = JoinGraph.from_pairs(["units.lot_id = lots.lot_id", "tests.unit_id = units.unit_id"],
                             time_columns={"units": "created_ts", "tests": "ts"})
guard = QueryGuard.for_duckdb(con, Policy(max_estimated_rows=3_000_000, max_result_rows=1_000, timeout_s=5,
                                          large_tables=frozenset({"units", "tests"})))
approver = console_approver() if "--ask" in sys.argv else PolicyApprover(allow_narrow=True)
sup = Supervisor(guard, graph, approver, top_rows=20)

questions = {
    "good question": "SELECT site_id, count(*) FROM units GROUP BY 1",
    "forgot the join condition": "SELECT u.unit_id, t.measure FROM units u, tests t WHERE u.lot_id = 42",
    "joined on the wrong key": "SELECT u.unit_id, l.supplier_id FROM units u JOIN lots l ON u.site_id = l.supplier_id",
    "every row": "SELECT * FROM tests",
}
for label, sql in questions.items():
    o = sup.handle(sql, session="demo-agent")
    rows = len(o.result.rows) if o.result else 0
    print(f"{label:27} {o.status:9} {o.diagnosis.fault or '':24} rows={rows}")
    if o.final_sql and o.final_sql != sql:
        print(f"{'':27} ran: {o.final_sql}")
