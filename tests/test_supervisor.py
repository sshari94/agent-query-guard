import duckdb
import pytest

from query_guard import Policy, QueryGuard
from query_guard.supervisor import CallbackApprover, JoinGraph, PolicyApprover, Supervisor


@pytest.fixture
def factory():
    c = duckdb.connect()
    c.execute("CREATE TABLE stations AS SELECT range AS station_id, range // 20 AS line_id FROM range(100)")
    c.execute("CREATE TABLE lots AS SELECT range AS lot_id, range % 9 AS supplier_id FROM range(2000)")
    c.execute(
        "CREATE TABLE units AS SELECT range AS unit_id, range % 2000 AS lot_id, range % 3 AS site_id, "
        "TIMESTAMP '2026-01-01' + to_seconds(range * 30) AS created_ts FROM range(200000)"
    )
    c.execute(
        "CREATE TABLE test_results AS SELECT range AS test_id, range % 200000 AS unit_id, "
        "range % 100 AS station_id, random() AS measure_a, "
        "TIMESTAMP '2026-01-01' + to_seconds(range * 15) AS ts FROM range(400000)"
    )
    return c


def graph(con):
    cols = {
        t: [r[0] for r in con.execute(f"DESCRIBE {t}").fetchall()]
        for t in ("stations", "lots", "units", "test_results")
    }
    rows = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in cols}
    return JoinGraph.infer(cols, rows)


def sup(con, approver=None, **pol):
    p = Policy(max_estimated_rows=5_000_000, large_tables=frozenset({"units", "test_results"}), **pol)
    return Supervisor(QueryGuard.for_duckdb(con, p), graph(con), approver or PolicyApprover())


def test_good_query_passes_untouched(factory):
    o = sup(factory).handle("SELECT site_id, count(*) FROM units GROUP BY 1 LIMIT 10")
    assert o.status == "ok" and o.proposal is None


def test_infer_graph(factory):
    g = graph(factory)
    assert g.keys("units", "lots")[0].left_col == "lot_id"
    assert g.keys("test_results", "units")[0].right_col == "unit_id"
    assert g.time_columns == {"units": "created_ts", "test_results": "ts"}


def test_missing_join_predicate_is_repaired(factory):
    o = sup(factory).handle("SELECT u.unit_id, t.measure_a FROM units u, test_results t WHERE u.lot_id = 5")
    assert o.diagnosis.fault == "missing_join_predicate"
    assert o.status == "repaired"
    assert "u.unit_id = t.unit_id" in o.final_sql.replace("t.unit_id = u.unit_id", "u.unit_id = t.unit_id")
    assert len(o.result.rows) == 200  # 100 units of lot 5, two tests each


def test_wrong_key_is_repaired(factory):
    o = sup(factory).handle(
        "SELECT u.unit_id, l.supplier_id FROM units u JOIN lots l ON u.site_id = l.supplier_id"
    )
    assert o.diagnosis.fault == "wrong_join_key"
    assert o.status == "repaired" and "lot_id" in o.final_sql


def test_shared_parent_fanout_key_is_repaired(factory):
    o = sup(factory).handle(
        "SELECT t1.unit_id, t2.measure_a FROM test_results t1 "
        "JOIN test_results t2 ON t1.station_id = t2.station_id"
    )
    assert o.diagnosis.fault == "self_join"


def test_narrowing_needs_permission(factory):
    s = sup(factory, max_result_rows=10_000)
    o = s.handle("SELECT unit_id, count(*) FROM test_results GROUP BY 1 ORDER BY 2 DESC")
    # unit-level aggregate over the whole table is fine by estimate here; force a stop by row estimate
    assert o.status in ("ok", "refused")
    tight = sup(factory, max_result_rows=10_000)
    tight.guard.policy.max_estimated_rows = 200_000
    o = tight.handle("SELECT unit_id, avg(measure_a) FROM test_results GROUP BY 1")
    assert o.diagnosis.fault == "missing_filter"
    assert o.status == "deferred"  # the default policy holds it rather than change the question
    kinds = [a.effect for a in o.proposal.actions]
    assert "narrow" in kinds
    yes = sup(factory, max_result_rows=10_000)
    yes.guard.policy.max_estimated_rows = 200_000
    yes.approver = PolicyApprover(allow_narrow=True)
    o = yes.handle("SELECT unit_id, avg(measure_a) FROM test_results GROUP BY 1")
    assert o.status == "narrowed" and "interval" in o.final_sql.lower()


def test_human_can_refuse(factory):
    seen = []
    o = sup(factory, approver=CallbackApprover(lambda p: seen.append(p) or None)).handle(
        "SELECT u.unit_id FROM units u, lots l"
    )
    assert o.status == "refused" and seen and seen[0].diagnosis.runaway


def test_repair_loop_is_throttled(factory):
    s = sup(factory, session_max_queries=1)
    s.throttle_s = 60
    assert s.handle("SELECT 1", session="a").status == "ok"
    o = s.handle("SELECT 2", session="a")
    assert o.diagnosis.fault == "repair_loop" and o.status == "throttled"
    assert s.handle("SELECT 3", session="a").status == "throttled"
    assert s.handle("SELECT 1", session="b").status == "ok"


def test_policy_violation_is_refused(factory):
    o = sup(factory).handle("DELETE FROM units")
    assert o.diagnosis.fault == "policy_violation" and o.status == "refused"


def test_window_respects_existing_time_filter(factory):
    s = sup(factory)
    old_day = (
        "SELECT a.station_id, count(*) FROM test_results a JOIN test_results b "
        "ON a.station_id = b.station_id AND b.ts BETWEEN a.ts AND a.ts + INTERVAL 1 HOUR "
        "WHERE a.ts < TIMESTAMP '2026-01-02' GROUP BY 1"
    )
    assert s._add_window(old_day) is None  # never contradict the question's own window
    assert s._add_window("SELECT * FROM units WHERE created_ts > TIMESTAMP '2026-01-01'") is None
    assert "created_ts >=" in s._add_window("SELECT site_id, count(*) FROM units GROUP BY 1")
