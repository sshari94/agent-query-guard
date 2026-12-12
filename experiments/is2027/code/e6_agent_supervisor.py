"""E6: a language-model supervisor agent as the approver.

For every corpus query the guard stops, the supervisor builds its proposal (diagnosis plus guard-
checked options) without executing anything, and an LLM supervisor agent (AgentApprover) picks an
option. We record its choice, how often it agrees with the policy supervisor, how often it refuses,
and its decision latency.
Usage: GROUNDED_AGENTS_API_KEY=... python e6_agent_supervisor.py --db analytics.duckdb --threshold 5793600 \
         --model claude-haiku-5-5 --out e6_duck.json
"""
import argparse
import json
import os
import time

from common import graph_duckdb, policy
from workload import agent_corpus

from query_guard import QueryGuard
from query_guard.supervisor import AgentApprover, PolicyApprover, Proposal, Supervisor


def anthropic_complete(model):
    import anthropic
    client = anthropic.Anthropic(api_key=os.environ.get("GROUNDED_AGENTS_API_KEY") or os.environ["ANTHROPIC_API_KEY"])

    def complete(prompt):
        for attempt in range(4):
            try:
                m = client.messages.create(model=model, max_tokens=4000,  # room for adaptive thinking
                                           messages=[{"role": "user", "content": prompt}])
                return "".join(b.text for b in m.content if getattr(b, "type", "") == "text")
            except Exception as e:  # noqa: BLE001 - retry transient API errors
                if attempt == 3:
                    raise
                time.sleep(2 ** attempt)
                last = e  # noqa: F841
    return complete


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--threshold", type=float, required=True)
    ap.add_argument("--model", default="claude-haiku-5-5")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    import duckdb
    con = duckdb.connect(a.db, read_only=True)
    con.execute("SET threads = 2")
    guard = QueryGuard.for_duckdb(con, policy(a.threshold))
    sup = Supervisor(guard, graph_duckdb(con))
    agent = AgentApprover(anthropic_complete(a.model))
    pol = PolicyApprover(allow_narrow=True)
    rows = []
    for q in agent_corpus():
        d = guard.check(q["sql"], session=q["qid"])
        if d.allowed:
            continue
        from query_guard.guard import Result
        res = Result("blocked", d)
        diag = sup.diagnose(q["sql"], res)
        p = Proposal(q["qid"], q["sql"], d, diag, sup.propose(q["sql"], diag, d, q["qid"]))
        ag = agent.decide(p)
        po = pol.decide(p)
        pick = lambda c: None if c is None else {"kind": p.actions[c].kind, "effect": p.actions[c].effect}  # noqa: E731
        rows.append({"qid": q["qid"], "family": q["family"], "fault": diag.fault,
                     "options": [f"{x.kind}/{x.effect}" for x in p.actions],
                     "agent_choice": ag.choice, "agent_action": pick(ag.choice), "agent_s": round(ag.seconds, 3),
                     "agent_why": ag.note, "policy_choice": po.choice, "policy_action": pick(po.choice)})
        print(q["qid"], diag.fault, rows[-1]["options"], ag.choice, po.choice, flush=True)
    with open(a.out, "w") as f:
        json.dump({"args": vars(a), "rows": rows}, f, indent=1)


if __name__ == "__main__":
    main()
