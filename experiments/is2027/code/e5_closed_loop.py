"""E5: the closed loop on a live dashboard.

Same interference model as the paper's E2 (four dashboard threads, six interactive agent sessions
drawing from the 222-query corpus, exponential think time with mean 3 s), with the packaged
QueryGuard (G1-G4) and four ways of handling a stopped query:

  dashboard_only  no agents (baseline for this session)
  block           guard only: the agent gets the refusal and retries the same query up to 3 times
  sup_policy      supervisor; a policy supervisor approves repairs, narrowing rewrites and holds at once
  sup_human       supervisor; a simulated person approves after a delay (lognormal, median 8 s,
                  capped at 60 s), accepts every repair and 85% of narrowing rewrites, refuses the rest
  sup_agent       supervisor; a supervisor agent (LLM) chooses; needs --llm (optional)

A question counts as answered when the agent gets rows back: directly, or through a repair or a
narrowing rewrite (reported separately). Deferred and throttled queries are not answered.
Usage: python e5_closed_loop.py --engine duckdb --db analytics.duckdb --threshold 5793600 --seed 11 --out e5_duck_s11.json
"""
import argparse
import json
import math
import random
import threading
import time

from common import graph_duckdb, graph_postgres, policy
from workload import agent_corpus, dashboard_queries

from query_guard import QueryGuard
from query_guard.supervisor import CallbackApprover, PolicyApprover, Supervisor

MAX_RETRIES = 3
RETRY_PAUSE_S = 1.0
THINK_MEAN_S = 3.0
CONFIGS = ["dashboard_only", "block", "sup_policy", "sup_human"]


def human_approver(seed, stop_at):
    rng = random.Random(seed)

    def ask(p):
        delay = min(60.0, math.exp(rng.gauss(math.log(8.0), 0.8)))
        time.sleep(max(0.0, min(delay, stop_at - time.time())))
        for i, a in enumerate(p.actions):
            if a.effect == "repair":
                return i
            if a.effect == "narrow":
                return i if rng.random() < 0.85 else None
        return None

    return CallbackApprover(ask, "simulated_human")


def make_engine(a):
    if a.engine == "duckdb":
        import duckdb
        con = duckdb.connect(a.db, read_only=True)
        con.execute(f"SET threads = {a.threads}")
        con.execute("SET enable_progress_bar = false")
        graph = graph_duckdb(con)
        return {
            "graph": graph,
            "dash_conn": lambda: con.cursor(),
            "agent_conn": lambda: con.cursor(),
            "guard": lambda c, pol: QueryGuard.for_duckdb(c, pol),
            "dash_exec": lambda c, q: c.execute(q).fetchall(),
            "cancel": lambda c: c.interrupt(),
            "sql": lambda s: s,
            "close": con.close,
        }
    import psycopg
    import sqlglot
    dsn = a.dsn

    def pg():
        return psycopg.connect(dsn)

    graph = graph_postgres(pg())

    def dash_exec(c, q):
        with c.cursor() as cur:
            cur.execute(q)
            cur.fetchall()
        c.rollback()

    return {
        "graph": graph,
        "dash_conn": pg,
        "agent_conn": pg,
        "guard": lambda c, pol: QueryGuard.for_postgres(c, pol),
        "dash_exec": dash_exec,
        "cancel": lambda c: c.cancel_safe() if hasattr(c, "cancel_safe") else c.cancel(),
        "sql": lambda s: sqlglot.transpile(s, read="duckdb", write="postgres")[0],
        "close": lambda: None,
    }


def run(a, eng, config, seed):
    stop = time.time() + a.duration
    t_start = time.time()
    dash_lat, log = [], []
    lock = threading.Lock()
    conns = []

    def dashboard(i):
        c = eng["dash_conn"]()
        qs = [eng["sql"](q) for q in dashboard_queries(seed + i)]
        k = 0
        while time.time() < stop:
            t = time.time()
            eng["dash_exec"](c, qs[k % len(qs)])
            with lock:
                dash_lat.append(time.time() - t)
            k += 1

    def agent(i):
        c = eng["agent_conn"]()
        with lock:
            conns.append(c)
        pol = policy(a.threshold, session_budget_s=15.0, window_s=60.0)
        guard = eng["guard"](c, pol)
        if config == "sup_policy":
            approver = PolicyApprover(allow_narrow=True)
        elif config == "sup_human":
            approver = human_approver(seed * 1000 + i, stop)
        else:
            approver = None
        sup = Supervisor(guard, eng["graph"], approver) if approver else None
        corpus = [{**q, "sql": eng["sql"](q["sql"])} for q in agent_corpus()]
        rng = random.Random(seed * 100 + i)
        rng.shuffle(corpus)
        k = 0
        while time.time() < stop:
            q = corpus[k % len(corpus)]
            k += 1
            for attempt in range(1 + MAX_RETRIES):
                if time.time() >= stop:
                    break
                if attempt:
                    time.sleep(RETRY_PAUSE_S)
                t0 = time.time()
                if sup is None:
                    r = guard.run(q["sql"], session=f"agent{i}")
                    rec = {"status": r.status, "reason": r.decision.reason, "exec_s": r.seconds,
                           "rows": len(r.rows), "fault": None, "approval_s": None}
                    done = r.status == "ok"
                else:
                    o = sup.handle(q["sql"], session=f"agent{i}")
                    res = o.result
                    rec = {"status": o.status, "reason": o.proposal.decision.reason if o.proposal else None,
                           "exec_s": res.seconds if res and o.status in ("ok", "repaired", "narrowed") else 0.0,
                           "rows": len(res.rows) if res else 0, "fault": o.diagnosis.fault,
                           "approval_s": o.approval.seconds if o.approval else None,
                           "supervisor_s": o.supervisor_seconds}
                    done = o.status in ("ok", "repaired", "narrowed", "deferred", "throttled")
                with lock:
                    log.append({"agent": i, "qid": q["qid"], "family": q["family"], "attempt": attempt,
                                "t_end": time.time() - t_start, "wall_s": time.time() - t0, **rec})
                if done:
                    break
            time.sleep(min(rng.expovariate(1 / THINK_MEAN_S), max(0.0, stop - time.time())))

    def closer():
        time.sleep(max(0.0, stop - time.time()))
        with lock:
            for c in conns:
                try:
                    eng["cancel"](c)
                except Exception:
                    pass

    ts = [threading.Thread(target=dashboard, args=(i,)) for i in range(a.dash)]
    if config != "dashboard_only":
        ts += [threading.Thread(target=agent, args=(i,)) for i in range(a.agents)]
        ts.append(threading.Thread(target=closer))
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return {"config": config, "seed": seed, "duration": a.duration, "dash_latencies": dash_lat, "agent_log": log}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", choices=["duckdb", "postgres"], required=True)
    ap.add_argument("--db")
    ap.add_argument("--dsn", default="host=localhost port=5433 user=postgres password=qg dbname=qg")
    ap.add_argument("--threshold", type=float, required=True)
    ap.add_argument("--duration", type=float, default=120)
    ap.add_argument("--dash", type=int, default=4)
    ap.add_argument("--agents", type=int, default=6)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--configs", default=",".join(CONFIGS))
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    eng = make_engine(a)
    runs = []
    for cfg in a.configs.split(","):
        print("running", cfg, flush=True)
        runs.append(run(a, eng, cfg, a.seed))
        time.sleep(3)
    eng["close"]()
    with open(a.out, "w") as f:
        json.dump({"args": vars(a), "runs": runs}, f)
