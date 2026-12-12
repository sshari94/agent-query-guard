"""E4: what the supervisor does with each corpus query, run one at a time on an idle engine.

For every query: the guard's verdict, the supervisor's diagnosis, the actions it proposes (each
re-checked by the guard), and, with an approver that accepts any action, whether the carried-out
action ran within the interactive limits. For the six repairable templates (dropped or wrong join
keys) the repaired result is compared with the intended query's result (EXCEPT ALL both ways).
Usage: python e4_supervisor.py --engine duckdb --db analytics.duckdb --threshold 5793600 --out e4_duck.json
       python e4_supervisor.py --engine postgres --dsn "dbname=qg port=5433" --threshold 2000000 --out e4_pg.json
"""
import argparse
import gzip
import json
import time

from common import FAMILY_TO_FAULT, graph_duckdb, graph_postgres, intended_sql, policy
from workload import agent_corpus

from query_guard import QueryGuard
from query_guard.supervisor import PolicyApprover, Supervisor


def same_result(backend, a, b, timeout_s=60):
    q = f"SELECT (SELECT count(*) FROM (({a}) EXCEPT ALL ({b})) x) + (SELECT count(*) FROM (({b}) EXCEPT ALL ({a})) y)"
    ex = backend.execute(q, timeout_s, 1)
    return None if ex.status != "ok" else ex.rows[0][0] == 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", choices=["duckdb", "postgres"], required=True)
    ap.add_argument("--db")
    ap.add_argument("--dsn", default="dbname=qg port=5433")
    ap.add_argument("--threshold", type=float, required=True)
    ap.add_argument("--labels", help="E1 ground truth (json or json.gz) with per-query harmful labels")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    if a.engine == "duckdb":
        import duckdb
        con = duckdb.connect(a.db, read_only=True)
        con.execute("SET threads = 4")
        guard = QueryGuard.for_duckdb(con, policy(a.threshold))
        graph = graph_duckdb(con)
        dialect_sql = lambda s: s  # noqa: E731
    else:
        import psycopg
        import sqlglot
        con = psycopg.connect(a.dsn, autocommit=False)
        graph = graph_postgres(con)
        guard = QueryGuard.for_postgres(con, policy(a.threshold))
        dialect_sql = lambda s: sqlglot.transpile(s, read="duckdb", write="postgres")[0]  # noqa: E731

    labels = {}
    if a.labels:
        op = gzip.open if a.labels.endswith(".gz") else open
        with op(a.labels, "rt") as f:
            e1 = json.load(f)
        for q in e1["queries"]:
            labels[q["qid"]] = q.get("harmful")

    sup = Supervisor(guard, graph, PolicyApprover(allow_narrow=True))
    rows = []
    for q in agent_corpus():
        sql = dialect_sql(q["sql"])
        t = time.perf_counter()
        o = sup.handle(sql, session=q["qid"])
        wall = time.perf_counter() - t
        rec = {
            "qid": q["qid"], "family": q["family"], "template": q["template"], "harmful": labels.get(q["qid"]),
            "guard": o.result.status if o.status == "ok" else (o.proposal.decision.reason if o.proposal else o.status),
            "fault": o.diagnosis.fault, "expected_fault": FAMILY_TO_FAULT.get(q["family"]),
            "status": o.status, "seconds": round(wall, 4), "supervisor_s": round(o.supervisor_seconds, 5),
            "actions": [{"kind": x.kind, "effect": x.effect, "rows_before": x.estimated_rows_before,
                         "rows_after": x.estimated_rows_after, "sql": x.sql} for x in (o.proposal.actions if o.proposal else [])],
            "final_sql": o.final_sql,
            "final_status": o.result.status if o.result else None,
            "final_seconds": round(o.result.seconds, 4) if o.result else None,
            "final_rows": len(o.result.rows) if o.result else None,
            "final_truncated": o.result.truncated if o.result else None,
        }
        intended = intended_sql(q)
        if intended and o.status == "repaired":
            rec["matches_intended"] = same_result(guard.backend, o.final_sql, dialect_sql(intended))
        if a.engine == "postgres":
            con.rollback()
        rows.append(rec)
        print(q["qid"], rec["guard"], rec["fault"], rec["status"], rec.get("matches_intended", ""), flush=True)
    with open(a.out, "w") as f:
        json.dump({"args": vars(a), "rows": rows}, f, indent=1)


if __name__ == "__main__":
    main()
