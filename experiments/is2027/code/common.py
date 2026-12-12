"""Shared setup for the Information Systems revision experiments (closed-loop supervisor)."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "pvldb2027", "code"))  # workload.py: corpus + dashboard

from query_guard import Policy  # noqa: E402
from query_guard.supervisor import JoinGraph  # noqa: E402

LARGE = frozenset({"unit_events", "test_results", "units"})
FAMILY_TO_FAULT = {
    "X1_cartesian": "missing_join_predicate",
    "X2_wrong_key": "wrong_join_key",
    "X3_no_filter_highcard": "missing_filter",
    "X4_unbounded": "unbounded_result",
    "X5_self_join": "self_join",
    "X6_full_sort": "full_sort",
}

# What each repairable mutant was meant to ask (the same question with the correct join key).
# Applied as text substitutions to the filled mutant, so parameters stay identical.
INTENDED = {
    "M00": ("FROM units u, test_results t WHERE", "FROM units u JOIN test_results t ON u.unit_id = t.unit_id WHERE"),
    "M01": ("FROM units u, lots l, scrap s WHERE",
            "FROM units u JOIN lots l ON u.lot_id = l.lot_id JOIN scrap s ON s.unit_id = u.unit_id WHERE"),
    "M02": ("FROM scrap s CROSS JOIN stations st WHERE", "FROM scrap s JOIN stations st ON s.station_id = st.station_id WHERE"),
    "M03": ("ON e.station_id = t.station_id", "ON e.unit_id = t.unit_id"),
    "M04": ("ON u.site_id = l.supplier_id", "ON u.lot_id = l.lot_id"),
    "M05": ("ON s.station_id = e.station_id", "ON s.unit_id = e.unit_id"),
}


def intended_sql(q):
    sub = INTENDED.get(q["template"])
    if not sub:
        return None
    assert sub[0] in q["sql"], (q["qid"], q["sql"])
    return q["sql"].replace(*sub)


def policy(threshold, timeout_s=5.0, max_rows=100_000, session_budget_s=None, window_s=60.0):
    """The paper's G1-G4 settings expressed with the packaged library."""
    return Policy(max_estimated_rows=int(threshold), timeout_s=timeout_s, max_result_rows=max_rows,
                  large_tables=LARGE, session_budget_s=session_budget_s, session_window_s=window_s)


def graph_duckdb(con):
    cols = {t: [r[0] for r in con.execute(f"DESCRIBE {t}").fetchall()] for (t,) in con.execute("SHOW TABLES").fetchall()}
    rows = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in cols}
    return JoinGraph.infer(cols, rows)


def graph_postgres(conn):
    cur = conn.cursor()
    cur.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public' "
                "ORDER BY table_name, ordinal_position")
    cols = {}
    for t, c in cur.fetchall():
        cols.setdefault(t, []).append(c)
    rows = {}
    for t in cols:
        cur.execute(f"SELECT count(*) FROM {t}")
        rows[t] = cur.fetchone()[0]
    conn.rollback()
    return JoinGraph.infer(cols, rows)
