# Closed-loop experiments (E4–E6)

Code, raw results and analysis for the closed-loop part of the paper: the supervisor that diagnoses a stopped
agent query, proposes counter-actions that the guard re-checks, has a policy, a person or a supervisor agent
approve one, and carries it out (`src/query_guard/supervisor.py`). E1–E3 are in `../pvldb2027`.

All data is synthetic (the same generator and seed as E1–E3).

## Layout
- `code/common.py`: shared settings (large tables, fault class per corpus family, the intended query for each join-key template, policy and join graphs).
- `code/e4_supervisor.py`: E4, every corpus query through the supervisor on an idle engine; repaired results compared with the intended query (`EXCEPT ALL` both ways).
- `code/e5_closed_loop.py`, `code/run_e5.sh`: E5, live dashboard with six agent sessions; configurations `dashboard_only`, `block` (full guard, refusals only), `sup_policy` (policy approves repairs, holds and narrowings) and `sup_human` (simulated person: log-normal delay, median 8 s, cap 60 s; approves every repair and 85% of narrowings). Five 120 s runs per configuration and engine, seeds 11–15.
- `code/e6_agent_supervisor.py`: E6, a language model (Claude Haiku 5.5) as the approver for the 72 queries stopped on DuckDB. Needs an Anthropic API key in `GROUNDED_AGENTS_API_KEY` or `ANTHROPIC_API_KEY`; the raw choices and reasons are in `results/e6_duck.json`, so the analysis does not need a key.
- `code/analyze_is.py`: tables and tests (`python3 analyze_is.py ../results ../results`), writes `summary_is.json`.
- `results/`: raw results (`e4_*.json`, `e5_*_s*.json`, `e6_duck.json`) and `summary_is.json`.

## Run
With Docker (from the repository root):
```bash
docker compose up -d postgres
docker compose run --rm aqg gendb      # DuckDB database into ./data
docker compose run --rm aqg pgload     # load PostgreSQL
docker compose run --rm aqg e4
docker compose run --rm aqg e5         # about 90 minutes
docker compose run --rm -e RES=/data aqg analyze   # without RES: recompute from the included results
```
Without Docker: `pip install -e ".[duckdb,postgres]" numpy scipy`, generate the database with
`../pvldb2027/code/gen_db.py`, load PostgreSQL with `../pvldb2027/code/pg_load.py`, then run the scripts above
(`DB_DIR=<dir with analytics.duckdb> bash code/run_e5.sh`).

Note: E6 was run on the supervisor version before the time-filter rule (no window is added to a question that
already constrains a time column). The rule was added because of what the supervisor agent found; E4 and E5 were
re-run with it.
