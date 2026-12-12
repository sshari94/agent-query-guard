"""Tables and statistics for the revision experiments (E4-E6).
Usage: python analyze_is.py <results_dir> <out_dir>
Writes summary_is.json and prints the numbers used in the paper."""
import collections
import glob
import json
import os
import statistics
import sys

import numpy as np
from scipy import stats

RES, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)
summary = {}


def ci(xs):
    xs = np.asarray(xs, float)
    if len(xs) < 2:
        return float(xs.mean()), 0.0
    h = stats.t.ppf(0.975, len(xs) - 1) * xs.std(ddof=1) / np.sqrt(len(xs))
    return float(xs.mean()), float(h)


# ---------------- E4 ----------------
for eng in ("duck", "pg"):
    p = os.path.join(RES, f"e4_{eng}.json")
    if not os.path.exists(p):
        continue
    rows = json.load(open(p))["rows"]
    stopped = [r for r in rows if r["status"] != "ok"]
    mut = [r for r in rows if r["family"] != "benign"]
    harmful = [r for r in rows if r["harmful"]]
    s = {
        "queries": len(rows),
        "stopped": len(stopped),
        "stopped_harmful": sum(1 for r in stopped if r["harmful"]),
        "harmful": len(harmful),
        "harmful_admitted": [r["qid"] for r in harmful if r["status"] == "ok"],
        "benign_stopped": [r["qid"] for r in rows if r["family"] == "benign" and r["status"] != "ok"],
        "diagnosis_correct": sum(1 for r in stopped if r["expected_fault"] and r["fault"] == r["expected_fault"]),
        "diagnosis_of_mutants": sum(1 for r in stopped if r["expected_fault"]),
        "outcomes": dict(collections.Counter(r["status"] for r in stopped)),
        "outcomes_by_family": {f: dict(collections.Counter(r["status"] for r in stopped if r["family"] == f))
                               for f in sorted({r["family"] for r in stopped})},
        "repairs": sum(1 for r in rows if r["status"] == "repaired"),
        "repairs_match_intended": sum(1 for r in rows if r.get("matches_intended") is True),
        "repairs_checked": sum(1 for r in rows if "matches_intended" in r),
        "final_ok_after_action": sum(1 for r in stopped if r["status"] in ("repaired", "narrowed") and r["final_status"] == "ok"),
        "final_seconds_max": max([r["final_seconds"] or 0 for r in stopped if r["status"] in ("repaired", "narrowed")] or [0]),
        "final_seconds_median": statistics.median([r["final_seconds"] or 0 for r in stopped if r["status"] in ("repaired", "narrowed")] or [0]),
        "supervisor_ms_median": statistics.median([r["supervisor_s"] * 1000 for r in stopped]) if stopped else None,
        "supervisor_ms_max": max([r["supervisor_s"] * 1000 for r in stopped]) if stopped else None,
        "options_per_stop_median": statistics.median([len(r["actions"]) for r in stopped]) if stopped else None,
    }
    summary[f"e4_{eng}"] = s

# ---------------- E5 ----------------
ANSWER = ("ok", "repaired", "narrowed")
RETRY_PAUSE = 1.0
for eng in ("duck", "pg"):
    files = sorted(glob.glob(os.path.join(RES, f"e5_{eng}_s*.json")))
    if not files:
        continue
    per = collections.defaultdict(lambda: collections.defaultdict(list))
    for f in files:
        d = json.load(open(f))
        base = None
        for run in d["runs"]:
            if run["config"] == "dashboard_only":
                base = np.percentile(run["dash_latencies"], 95)
                base_n = len(run["dash_latencies"])
        for run in d["runs"]:
            c = run["config"]
            p95 = np.percentile(run["dash_latencies"], 95)
            per[c]["p95_rel"].append(p95 / base)
            per[c]["thru_rel"].append(len(run["dash_latencies"]) / base_n)
            per[c]["p95_ms"].append(p95 * 1000)
            log = run["agent_log"]
            # A visit is one question asked by one agent, with its retries.
            visits, n = collections.defaultdict(list), collections.Counter()
            for x in log:
                if x["attempt"] == 0:
                    n[x["agent"]] += 1
                visits[(x["agent"], n[x["agent"]])].append(x)
            ans_b = ans_m = ans_rep = ans_nar = asked_b = asked_m = 0
            held = 0
            for v in visits.values():
                fam = v[0]["family"]
                st = [x["status"] for x in v]
                got = any(s in ANSWER for s in st)
                if fam == "benign":
                    asked_b += 1
                    ans_b += got
                else:
                    asked_m += 1
                    ans_m += got
                ans_rep += "repaired" in st
                ans_nar += "narrowed" in st
                held += any(s in ("deferred", "throttled") for s in st)
            stopped_visits = [v for v in visits.values() if v[0]["status"] not in ("ok",)]
            per[c]["stopped_visits"].append(len(stopped_visits))
            per[c]["stopped_answered_share"].append(
                sum(any(x["status"] in ANSWER for x in v) for v in stopped_visits) / max(1, len(stopped_visits)))
            per[c]["stopped_resolution_s_median"].append(statistics.median(
                [sum(x["wall_s"] for x in v) + RETRY_PAUSE * (len(v) - 1) for v in stopped_visits]) if stopped_visits else 0.0)
            per[c]["answered_share"].append((ans_b + ans_m) / max(1, asked_b + asked_m))
            per[c]["benign_answered"].append(ans_b)
            per[c]["mutant_answered"].append(ans_m)
            per[c]["answered"].append(ans_b + ans_m)
            per[c]["asked"].append(asked_b + asked_m)
            per[c]["repaired"].append(ans_rep)
            per[c]["narrowed"].append(ans_nar)
            per[c]["held"].append(held)
            per[c]["harmful_exec_s"].append(sum(x["exec_s"] or 0 for x in log if x["family"] != "benign"
                                                and x["status"] in ("ok", "timeout")))
            appr = [x["approval_s"] for x in log if x.get("approval_s") is not None]
            per[c]["approval_s_median"].append(statistics.median(appr) if appr else 0.0)
            sup = [x["supervisor_s"] * 1000 for x in log if x.get("supervisor_s")]
            per[c]["supervisor_ms_median"].append(statistics.median(sup) if sup else 0.0)
    out = {}
    for c, m in per.items():
        out[c] = {k: {"mean": ci(v)[0], "ci95": ci(v)[1], "runs": [round(x, 4) for x in v]} for k, v in m.items()}
    tests = {}
    for a, b in (("block", "sup_policy"), ("block", "sup_human"), ("sup_policy", "sup_human")):
        if a in per and b in per:
            for metric in ("p95_rel", "answered", "answered_share", "thru_rel"):
                x, y = per[a][metric], per[b][metric]
                tests[f"{a}_vs_{b}_{metric}"] = {
                    "welch_p": float(stats.ttest_ind(x, y, equal_var=False).pvalue),
                    "mwu_p": float(stats.mannwhitneyu(x, y, alternative="two-sided").pvalue)}
    summary[f"e5_{eng}"] = {"configs": out, "tests": tests, "runs": len(files)}

# ---------------- E6 ----------------
p = os.path.join(RES, "e6_duck.json")
if os.path.exists(p):
    rows = json.load(open(p))["rows"]
    agree = sum(1 for r in rows if r["agent_choice"] == r["policy_choice"])
    summary["e6"] = {
        "stopped": len(rows), "agree_with_policy": agree,
        "agent_actions": dict(collections.Counter(
            (r["agent_action"] or {}).get("kind", "refuse") + "/" + (r["agent_action"] or {}).get("effect", "-")
            for r in rows)),
        "agent_s_median": statistics.median([r["agent_s"] for r in rows]),
        "disagreements": [{"qid": r["qid"], "fault": r["fault"], "options": r["options"],
                           "agent": r["agent_choice"], "policy": r["policy_choice"], "why": r["agent_why"][:200]}
                          for r in rows if r["agent_choice"] != r["policy_choice"]],
    }

json.dump(summary, open(os.path.join(OUT, "summary_is.json"), "w"), indent=1)
print(json.dumps(summary, indent=1)[:6000])
