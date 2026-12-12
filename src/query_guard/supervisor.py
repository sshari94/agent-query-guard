"""Closed-loop mitigation for runaway agent queries.

The guard on its own refuses a query and tells the agent why. The supervisor goes three steps
further:

1. **Diagnose**: say whether a query is runaway or good and, if runaway, which fault it has
   (a missing or wrong join key, no filter on a large table, an unbounded result, a full sort,
   a self-join, an overrun at run time, or a repair loop across queries).
2. **Propose**: build a ranked list of counter-actions: a rewritten query that the guard has
   re-checked, a session throttle, deferral to a quiet period, or handing the reason back to
   the agent.
3. **Approve and act**: send the proposal to an approver (a person, a supervisor agent, or a
   policy) and carry out whatever it approves.

>>> sup = Supervisor(guard, JoinGraph.from_pairs(["units.lot_id = lots.lot_id"]), PolicyApprover())
>>> outcome = sup.handle(agent_sql, session="agent-7")
>>> outcome.status, outcome.final_sql
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlglot import exp

from . import static
from .guard import Decision, QueryGuard, Result

# --------------------------------------------------------------------------------------------
# Schema knowledge: which columns join which tables
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class JoinEdge:
    left: str
    left_col: str
    right: str
    right_col: str
    parent_rows: int | None = None  # rows of the referenced (parent) table; larger = more selective

    def flipped(self) -> JoinEdge:
        return JoinEdge(self.right, self.right_col, self.left, self.left_col, self.parent_rows)


@dataclass
class JoinGraph:
    """Valid join keys between tables.

    Edges come from foreign keys (``child.col = parent.key``) and from pairs of tables that
    reference the same parent (``a.unit_id = b.unit_id``). A shared-parent edge carries the
    parent's row count, so the supervisor can tell a selective key (one unit) from a fan-out
    key (one of 480 stations).
    """

    edges: list[JoinEdge] = field(default_factory=list)
    time_columns: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_pairs(
        cls,
        pairs: Iterable[str],
        time_columns: dict[str, str] | None = None,
        parent_rows: dict[str, int] | None = None,
    ) -> JoinGraph:
        """Build from strings such as ``"units.lot_id = lots.lot_id"`` (child first, parent second)."""
        parent_rows = parent_rows or {}
        g = cls(time_columns=dict(time_columns or {}))
        for p in pairs:
            m = re.fullmatch(r"\s*(\w+)\.(\w+)\s*=\s*(\w+)\.(\w+)\s*", p)
            if not m:
                raise ValueError(f"expected 'table.col = table.col', got {p!r}")
            a, ac, b, bc = m.groups()
            g.edges.append(JoinEdge(a, ac, b, bc, parent_rows.get(b)))
        g._add_shared_parent_edges()
        return g

    @classmethod
    def infer(
        cls,
        columns: dict[str, list[str]],
        row_counts: dict[str, int] | None = None,
        time_columns: dict[str, str] | None = None,
    ) -> JoinGraph:
        """Infer keys by naming convention: ``x_id`` in one table refers to the table that owns
        ``x_id`` as its first column (``units.lot_id`` -> ``lots.lot_id``)."""
        row_counts = row_counts or {}
        # The owner of x_id is the table named after x (lots owns lot_id); a first column that no
        # other table claims by name is also taken as that table's key.
        owner = {f"{_stem(t)}_id": t for t, cols in columns.items() if f"{_stem(t)}_id" in cols}
        firsts = [cols[0] for cols in columns.values() if cols]
        for t, cols in columns.items():
            if cols and cols[0].endswith("_id") and cols[0] not in owner and firsts.count(cols[0]) == 1:
                owner[cols[0]] = t
        pairs = [
            f"{t}.{c} = {owner[c]}.{c}"
            for t, cols in columns.items()
            for c in cols
            if c in owner and owner[c] != t
        ]
        if time_columns is None:
            time_columns = {}
            for t, cols in columns.items():
                for c in cols:
                    if c in ("ts", "created_ts", "event_ts", "timestamp", "created_at"):
                        time_columns[t] = c
                        break
        return cls.from_pairs(pairs, time_columns, row_counts)

    def _add_shared_parent_edges(self) -> None:
        by_parent: dict[tuple[str, str], list[JoinEdge]] = {}
        for e in self.edges:
            by_parent.setdefault((e.right, e.right_col), []).append(e)
        extra = []
        for kids in by_parent.values():
            for i, a in enumerate(kids):
                for b in kids[i + 1 :]:
                    if a.left != b.left:
                        extra.append(JoinEdge(a.left, a.left_col, b.left, b.left_col, a.parent_rows))
        self.edges.extend(extra)

    def keys(self, a: str, b: str) -> list[JoinEdge]:
        """Edges between tables a and b, most selective first."""
        out = []
        for e in self.edges:
            if e.left == a and e.right == b:
                out.append(e)
            elif e.left == b and e.right == a:
                out.append(e.flipped())
        # A direct foreign key to b's (or a's) own key column beats a shared parent.
        return sorted(out, key=lambda e: (not _is_direct(e), -(e.parent_rows or 0)))

    def is_edge(self, a: str, ac: str, b: str, bc: str) -> bool:
        return any(e.left_col == ac and e.right_col == bc for e in self.keys(a, b))


def _is_direct(e: JoinEdge) -> bool:
    return e.left_col == e.right_col and e.parent_rows is None or e.right_col.startswith(e.right.rstrip("s"))


# --------------------------------------------------------------------------------------------
# Diagnosis, proposals and approvals
# --------------------------------------------------------------------------------------------

FAULTS = (
    "missing_join_predicate",
    "wrong_join_key",
    "self_join",
    "missing_filter",
    "unbounded_result",
    "full_sort",
    "overrun",
    "repair_loop",
    "policy_violation",
    "unknown_expensive",
)


@dataclass
class Diagnosis:
    runaway: bool
    fault: str | None = None
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class Action:
    """A counter-action. ``effect`` says what it does to the question being asked:
    ``repair`` keeps the question and fixes the SQL, ``narrow`` answers a smaller question
    (a time window or the top rows), ``hold`` delays or throttles, ``return`` hands the
    reason back to the agent."""

    kind: str  # rewrite | throttle | defer | return
    effect: str  # repair | narrow | hold | return
    detail: str
    sql: str | None = None
    estimated_rows_before: int | None = None
    estimated_rows_after: int | None = None
    cooldown_s: float | None = None


@dataclass
class Proposal:
    session: str
    sql: str
    decision: Decision
    diagnosis: Diagnosis
    actions: list[Action]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def describe(self) -> str:
        """Plain-text summary for a person or a supervisor agent."""
        lines = [
            f"Session {self.session} sent a query that looks "
            f"{'runaway' if self.diagnosis.runaway else 'fine'}.",
            f"Fault: {self.diagnosis.fault or '-'}: {self.diagnosis.detail}",
            "Query:",
            self.sql,
            "Options:",
        ]
        for i, a in enumerate(self.actions):
            est = ""
            if a.estimated_rows_after is not None:
                est = f" (plan rows {a.estimated_rows_before or 0:,} -> {a.estimated_rows_after:,})"
            lines.append(f"  [{i}] {a.kind}/{a.effect}: {a.detail}{est}")
            if a.sql:
                lines.append(f"      {a.sql}")
        return "\n".join(lines)


@dataclass
class Approval:
    choice: int | None  # index into Proposal.actions, or None to refuse every option
    approver: str
    seconds: float = 0.0
    note: str = ""


class Approver:
    """Decides which proposed action, if any, is carried out."""

    name = "approver"

    def decide(self, proposal: Proposal) -> Approval:  # pragma: no cover - interface
        raise NotImplementedError


class PolicyApprover(Approver):
    """A rule-based supervisor: takes the first action whose effect is in ``allow``.

    By default it applies repairs and holds automatically and leaves narrowing rewrites, which
    change the question, to the agent (``allow_narrow=True`` lets it approve those too)."""

    name = "policy"

    def __init__(self, allow_narrow: bool = False, allow: Iterable[str] | None = None):
        self.allow = (
            set(allow)
            if allow is not None
            else {"repair", "hold", "return"} | ({"narrow"} if allow_narrow else set())
        )

    def decide(self, proposal: Proposal) -> Approval:
        t = time.perf_counter()
        for i, a in enumerate(proposal.actions):
            if a.effect in self.allow:
                return Approval(i, self.name, time.perf_counter() - t)
        return Approval(None, self.name, time.perf_counter() - t, "no allowed action")


class CallbackApprover(Approver):
    """A person (or any external system) decides through a callback.

    The callback receives the proposal and returns an action index or None. Use it to wire the
    supervisor to a chat message, a ticket, or a console prompt (see ``console_approver``)."""

    name = "human"

    def __init__(self, ask: Callable[[Proposal], int | None], name: str = "human"):
        self.ask = ask
        self.name = name

    def decide(self, proposal: Proposal) -> Approval:
        t = time.perf_counter()
        choice = self.ask(proposal)
        if choice is not None and not 0 <= choice < len(proposal.actions):
            choice = None
        return Approval(choice, self.name, time.perf_counter() - t)


def console_approver() -> CallbackApprover:
    """Ask on the terminal. Useful for demos and for an operator watching an agent."""

    def ask(p: Proposal) -> int | None:
        print(p.describe())
        raw = input("Choose an option number (blank to refuse): ").strip()
        return int(raw) if raw.isdigit() else None

    return CallbackApprover(ask, "console")


class AgentApprover(Approver):
    """A supervisor agent decides. ``complete`` is any function that sends a prompt to a
    language model and returns its text; the answer must contain the chosen option number."""

    name = "supervisor_agent"

    PROMPT = (
        "You supervise AI agents that query a shared analytical database also used by live "
        "dashboards. A query was stopped. Pick the option that best protects the database while "
        "still answering the agent's question. Prefer a repair that keeps the question; accept a "
        'narrower question only if no repair exists. Reply with JSON {{"choice": <number or null>, '
        '"why": "..."}}.\n\n{proposal}'
    )

    def __init__(self, complete: Callable[[str], str]):
        self.complete = complete

    def decide(self, proposal: Proposal) -> Approval:
        t = time.perf_counter()
        text = self.complete(self.PROMPT.format(proposal=proposal.describe()))
        choice, why = _parse_choice(text, len(proposal.actions))
        return Approval(choice, self.name, time.perf_counter() - t, why)


def _parse_choice(text: str, n: int) -> tuple[int | None, str]:
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            d = json.loads(m.group(0))
            c = d.get("choice")
            if isinstance(c, int) and 0 <= c < n:
                return c, str(d.get("why", ""))
            return None, str(d.get("why", ""))
        except (ValueError, AttributeError):
            pass
    m = re.search(r"\b(\d+)\b", text)
    if m and int(m.group(1)) < n:
        return int(m.group(1)), text.strip()[:200]
    return None, text.strip()[:200]


@dataclass
class Outcome:
    status: str  # ok | repaired | narrowed | throttled | deferred | refused | error | timeout
    sql: str
    final_sql: str | None
    result: Result | None
    diagnosis: Diagnosis
    proposal: Proposal | None = None
    approval: Approval | None = None
    seconds: float = 0.0
    supervisor_seconds: float = 0.0  # diagnose + propose, excluding approval and execution

    def message(self) -> str:
        """What to tell the agent."""
        if self.status == "ok":
            return "ok"
        a = (
            self.proposal.actions[self.approval.choice]
            if self.proposal and self.approval and self.approval.choice is not None
            else None
        )
        base = f"{self.diagnosis.fault}: {self.diagnosis.detail}"
        if a is None:
            return f"refused ({base})"
        if a.kind == "rewrite":
            return f"ran a rewritten query ({a.effect}: {a.detail}) because of {base}"
        return f"{a.kind}: {a.detail} ({base})"


# --------------------------------------------------------------------------------------------
# The supervisor
# --------------------------------------------------------------------------------------------


class Supervisor:
    """Runs agent SQL through the guard and closes the loop when the guard stops a query."""

    def __init__(
        self,
        guard: QueryGuard,
        graph: JoinGraph | None = None,
        approver: Approver | None = None,
        *,
        narrow_window: str = "7 DAY",
        top_rows: int = 100,
        throttle_s: float = 30.0,
        on_event: Callable[[dict], None] | None = None,
    ):
        self.guard = guard
        self.graph = graph or JoinGraph()
        self.approver = approver or PolicyApprover()
        self.narrow_window = narrow_window
        self.top_rows = top_rows
        self.throttle_s = throttle_s
        self.on_event = on_event
        self.deferred: list[tuple[str, str]] = []
        self._cooldown: dict[str, float] = {}
        self._latest_cache: dict[tuple[str, str], tuple[Any, float]] = {}
        self._lock = threading.Lock()

    @property
    def dialect(self) -> str:
        return self.guard.backend.dialect

    # -- main entry point ------------------------------------------------------------------
    def handle(self, sql: str, session: str = "default") -> Outcome:
        t0 = time.perf_counter()
        until = self._cooldown.get(session, 0.0)
        if time.monotonic() < until:
            d = Diagnosis(
                True, "repair_loop", f"session is throttled for {until - time.monotonic():.0f}s more"
            )
            return self._emit(Outcome("throttled", sql, None, None, d, seconds=time.perf_counter() - t0))

        result = self.guard.run(sql, session=session)
        if result.status == "ok":
            return self._emit(
                Outcome("ok", sql, sql, result, Diagnosis(False), seconds=time.perf_counter() - t0)
            )

        t1 = time.perf_counter()
        diag = self.diagnose(sql, result)
        proposal = Proposal(
            session, sql, result.decision, diag, self.propose(sql, diag, result.decision, session)
        )
        sup_s = time.perf_counter() - t1
        approval = self.approver.decide(proposal)
        outcome = self.act(proposal, approval, result)
        outcome.supervisor_seconds = sup_s
        outcome.seconds = time.perf_counter() - t0
        return self._emit(outcome)

    # -- step 1: diagnose ------------------------------------------------------------------
    def diagnose(self, sql: str, result: Result) -> Diagnosis:
        """Classify why a query was stopped, from its SQL, the guard's decision and the run."""
        d = result.decision
        if result.status == "error":
            return Diagnosis(False, None, result.error or "error")
        if d.reason in ("session_budget", "session_query_limit"):
            return Diagnosis(True, "repair_loop", d.detail, {"reason": d.reason})
        if d.reason in (
            "not_read_only",
            "multiple_statements",
            "denied_function",
            "denied_table",
            "table_not_allowed",
            "parse_error",
            "explain_failed",
        ):
            return Diagnosis(True, "policy_violation", d.detail, {"reason": d.reason})
        try:
            tree = static.parse(sql, self.dialect)
        except Exception as e:  # noqa: BLE001 - unparsable SQL cannot be diagnosed further
            return Diagnosis(True, "policy_violation", f"cannot parse: {e}")
        sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
        ev = {"reason": d.reason, "estimated_rows": d.estimated_rows, "status": result.status}
        if sel is None:
            return Diagnosis(True, "unknown_expensive", d.detail, ev)
        found = self._structural_fault(sel)
        if found:
            fault, detail, extra = found
            ev.update(extra)
            if result.status == "timeout":
                ev["overrun"] = True
            return Diagnosis(True, fault, detail, ev)
        if result.status == "timeout":
            return Diagnosis(True, "overrun", f"ran past {self.guard.policy.timeout_s}s", ev)
        return Diagnosis(True, "unknown_expensive", d.detail, ev)

    def _structural_fault(self, sel: exp.Select):
        aliases = _aliases(sel)
        preds = _equi_preds(sel, aliases)
        tables = set(aliases.values())
        # Self-join on a non-key column: the same table twice, linked by a non-unique column.
        names = list(aliases.values())
        for a, ac, b, bc in preds:
            if aliases[a] == aliases[b] and a != b and not (ac == bc and _is_own_key(aliases[a], ac)):
                return ("self_join", f"{aliases[a]} joined to itself on {ac}", {"table": aliases[a]})
        # Wrong key: two tables linked by a pair of columns that is not a key between them,
        # or by a shared parent much less selective than another one.
        for a, ac, b, bc in preds:
            ta, tb = aliases[a], aliases[b]
            if ta == tb:
                continue
            keys = self.graph.keys(ta, tb)
            if not keys:
                continue
            best = keys[0]
            if (best.left_col, best.right_col) == (ac, bc):
                continue
            if not self.graph.is_edge(ta, ac, tb, bc) or _less_selective(self.graph, ta, ac, tb, bc, best):
                return (
                    "wrong_join_key",
                    f"{ta}.{ac} = {tb}.{bc}; expected {ta}.{best.left_col} = {tb}.{best.right_col}",
                    {"pair": [a, b]},
                )
        # Missing join predicate: the FROM list falls into unlinked groups.
        groups = _components(list(aliases), preds)
        if len(groups) > 1:
            return (
                "missing_join_predicate",
                "no join condition links "
                + " and ".join("{" + ", ".join(sorted(aliases[x] for x in g)) + "}" for g in groups),
                {"groups": [sorted(g) for g in groups]},
            )
        large = tables & set(self.guard.policy.large_tables or tables)
        has_agg = bool(sel.find(exp.AggFunc)) or bool(sel.args.get("group"))
        has_limit = sel.args.get("limit") is not None
        where = sel.args.get("where")
        if has_agg and large and not self._has_time_filter(where, aliases):
            return ("missing_filter", f"aggregates {', '.join(sorted(large))} with no time filter", {})
        if not has_agg and not has_limit and sel.args.get("order") is not None:
            return ("full_sort", "sorts the whole result with no LIMIT", {})
        if not has_agg and not has_limit:
            return ("unbounded_result", "returns every matching row with no LIMIT", {})
        del names
        return None

    def _has_time_filter(self, where, aliases) -> bool:
        if where is None:
            return False
        for col in where.find_all(exp.Column):
            t = aliases.get(col.table) if col.table else None
            tc = self.graph.time_columns
            if (t and tc.get(t) == col.name) or (not t and col.name in tc.values()):
                return True
        return False

    # -- step 2: propose -------------------------------------------------------------------
    def propose(self, sql: str, diag: Diagnosis, decision: Decision, session: str) -> list[Action]:
        """Candidate counter-actions, most faithful to the question first. Each rewrite is kept
        only if the guard admits it; when a repair alone is still too expensive, the repair is
        combined with a narrower window."""
        f = diag.fault
        win = f"restrict to the latest {self.narrow_window.lower()}"
        top = f"return the first {self.top_rows} rows"
        cands: list[tuple[str, str, str | None]] = []  # (effect, detail, sql)
        if f in ("missing_join_predicate", "wrong_join_key"):
            fixed = self._repair_joins(sql)
            if fixed:
                cands.append(("repair", "use the schema's join key", fixed))
                cands.append(("narrow", "use the schema's join key and " + win, self._add_window(fixed)))
        if f in ("missing_filter", "overrun", "unknown_expensive", "self_join"):
            cands.append(("narrow", win, self._add_window(sql)))
        if f in ("unbounded_result", "full_sort", "overrun"):
            cands.append(("narrow", top, self._add_limit(sql)))
            w = self._add_window(sql)
            cands.append(("narrow", f"{win} and {top}", self._add_limit(w) if w else None))
        actions: list[Action] = []
        seen = set()
        for effect, detail, new in cands:
            if not new or new in seen:
                continue
            seen.add(new)
            a = self._checked(Action("rewrite", effect, detail, new), decision)
            if a:
                actions.append(a)
                if effect == "repair":
                    break  # an admitted repair makes the narrower variant unnecessary
        if f == "repair_loop":
            actions.append(
                Action(
                    "throttle",
                    "hold",
                    f"pause this session for {self.throttle_s:.0f}s",
                    cooldown_s=self.throttle_s,
                )
            )
        if f in (
            "self_join",
            "unknown_expensive",
            "overrun",
            "full_sort",
            "missing_filter",
            "missing_join_predicate",
            "wrong_join_key",
            "unbounded_result",
        ):
            actions.append(Action("defer", "hold", "queue the query to run when the database is quiet"))
        actions.append(Action("return", "return", f"refuse and tell the agent: {diag.fault}: {diag.detail}"))
        return actions

    def _checked(self, a: Action, before: Decision) -> Action | None:
        """Keep a rewrite only if the guard now admits it.

        A plain LIMIT over a scan or filter (no sort, aggregate, join or DISTINCT) stops after
        ``top_rows`` rows, so the optimizer's estimate for the scan underneath overstates its
        work; such a rewrite needs only the static rules, and the runtime limit still applies."""
        d = self.guard.check(a.sql, session="__supervisor__")
        if not d.allowed and d.reason == "estimated_rows" and self._streaming_limit(a.sql):
            d = Decision(True, None, "streaming LIMIT", d.estimated_rows, d.estimated_cost)
        if not d.allowed:
            return None
        a.estimated_rows_before, a.estimated_rows_after = before.estimated_rows, d.estimated_rows
        return a

    def _streaming_limit(self, sql: str) -> bool:
        tree = static.parse(sql, self.dialect)
        if not isinstance(tree, exp.Select) or tree.args.get("limit") is None:
            return False
        lim = tree.args["limit"].expression
        if not (isinstance(lim, exp.Literal) and int(lim.this) <= self.top_rows):
            return False
        blocking = (exp.Order, exp.Group, exp.AggFunc, exp.Join, exp.Distinct, exp.Window, exp.Subquery)
        return not any(tree.find(k) for k in blocking)

    def _repair_joins(self, sql: str) -> str | None:
        tree = static.parse(sql, self.dialect)
        sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
        if sel is None:
            return None
        aliases = _aliases(sel)
        changed = False
        # Replace wrong keys in place.
        for eq in list(_eq_nodes(sel)):
            lhs, rhs = eq.this, eq.expression
            if not (isinstance(lhs, exp.Column) and isinstance(rhs, exp.Column) and lhs.table and rhs.table):
                continue
            ta, tb = aliases.get(lhs.table), aliases.get(rhs.table)
            if not ta or not tb or ta == tb:
                continue
            keys = self.graph.keys(ta, tb)
            if not keys:
                continue
            best = keys[0]
            if (lhs.name, rhs.name) != (best.left_col, best.right_col) and (
                not self.graph.is_edge(ta, lhs.name, tb, rhs.name)
                or _less_selective(self.graph, ta, lhs.name, tb, rhs.name, best)
            ):
                eq.replace(_eq(lhs.table, best.left_col, rhs.table, best.right_col))
                changed = True
        # Link unlinked groups.
        preds = _equi_preds(sel, aliases)
        groups = _components(list(aliases), preds)
        while len(groups) > 1:
            link = None
            for x in groups[0]:
                for g in groups[1:]:
                    for y in g:
                        keys = self.graph.keys(aliases[x], aliases[y])
                        if keys:
                            link = (x, y, keys[0])
                            break
                    if link:
                        break
                if link:
                    break
            if not link:
                return None
            x, y, e = link
            pred = _eq(x, e.left_col, y, e.right_col)
            if not _attach_to_join(sel, y, pred) and not _attach_to_join(sel, x, pred):
                sel.where(pred, copy=False)
            preds.append((x, e.left_col, y, e.right_col))
            groups = _components(list(aliases), preds)
            changed = True
        return tree.sql(dialect=self.dialect) if changed else None

    def _add_window(self, sql: str) -> str | None:
        tree = static.parse(sql, self.dialect)
        sel = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
        if sel is None:
            return None
        aliases = _aliases(sel)
        large = [
            a
            for a, t in aliases.items()
            if t in self.graph.time_columns and t in (self.guard.policy.large_tables or set(aliases.values()))
        ]
        # A question that already constrains a time column (in WHERE or in a join condition,
        # e.g. b.ts BETWEEN a.ts AND ...) has its own window. Anchoring another one at the latest
        # timestamp could contradict it and return an empty answer, so we do not narrow it.
        tcols = set(self.graph.time_columns.values())
        conds = [sel.args.get("where")] + [j.args.get("on") for j in sel.args.get("joins") or []]
        for cond in conds:
            if cond is not None and any(c.name in tcols for c in cond.find_all(exp.Column)):
                return None
        n, unit = self.narrow_window.split()
        for a in dict.fromkeys(large):
            t = aliases[a]
            col = self.graph.time_columns[t]
            latest = self._latest(t, col)
            if latest is None:
                return None
            # A literal bound (not a subquery) lets the optimizer push the filter into the scan,
            # so the guard's estimate reflects the narrower question.
            cond = static.parse(
                f"{a}.{col} >= CAST('{latest}' AS TIMESTAMP) - INTERVAL '{n}' {unit}", self.dialect
            )
            sel.where(cond, copy=False)
        return tree.sql(dialect=self.dialect)

    def _latest(self, table: str, col: str):
        """Latest timestamp of a table (cached briefly; max() on a sorted or indexed column is cheap)."""
        key = (table, col)
        hit = self._latest_cache.get(key)
        if hit and time.monotonic() - hit[1] < 60:
            return hit[0]
        ex = self.guard.backend.execute(f"SELECT max({col}) FROM {table}", self.guard.policy.timeout_s, 1)
        v = ex.rows[0][0] if ex.status == "ok" and ex.rows else None
        self._latest_cache[key] = (v, time.monotonic())
        return v

    def _add_limit(self, sql: str) -> str | None:
        tree = static.parse(sql, self.dialect)
        if not isinstance(tree, exp.Query):
            return None
        limit = tree.args.get("limit")
        if limit is not None:
            return None
        return tree.limit(self.top_rows).sql(dialect=self.dialect)

    # -- step 3: act -----------------------------------------------------------------------
    def act(self, proposal: Proposal, approval: Approval, first: Result) -> Outcome:
        diag = proposal.diagnosis
        if approval.choice is None:
            return Outcome("refused", proposal.sql, None, first, diag, proposal, approval)
        a = proposal.actions[approval.choice]
        if a.kind == "rewrite":
            d = self.guard.check(a.sql, session=proposal.session)
            if not d.allowed and d.reason == "estimated_rows" and self._streaming_limit(a.sql):
                d = Decision(True, None, "streaming LIMIT", d.estimated_rows, d.estimated_cost)
            r = self.guard.run_admitted(a.sql, proposal.session, d)
            status = {"repair": "repaired", "narrow": "narrowed"}[a.effect] if r.status == "ok" else r.status
            return Outcome(status, proposal.sql, a.sql, r, diag, proposal, approval)
        if a.kind == "throttle":
            with self._lock:
                self._cooldown[proposal.session] = time.monotonic() + (a.cooldown_s or self.throttle_s)
            return Outcome("throttled", proposal.sql, None, first, diag, proposal, approval)
        if a.kind == "defer":
            with self._lock:
                self.deferred.append((proposal.session, proposal.sql))
            return Outcome("deferred", proposal.sql, None, first, diag, proposal, approval)
        return Outcome("refused", proposal.sql, None, first, diag, proposal, approval)

    def run_deferred(self, max_queries: int | None = None) -> list[Result]:
        """Run queued queries, for example from a scheduler in a quiet period. The guard still
        applies its runtime and row limits; only the admission checks are relaxed by the caller's
        choice of policy."""
        out = []
        while self.deferred and (max_queries is None or len(out) < max_queries):
            session, sql = self.deferred.pop(0)
            out.append(
                self.guard.backend.execute(
                    sql, self.guard.policy.timeout_s, self.guard.policy.max_result_rows
                )
            )
        return out

    def _emit(self, o: Outcome) -> Outcome:
        if self.on_event:
            a = (
                o.proposal.actions[o.approval.choice]
                if o.proposal and o.approval and o.approval.choice is not None
                else None
            )
            self.on_event(
                {
                    "ts": time.time(),
                    "status": o.status,
                    "fault": o.diagnosis.fault,
                    "sql": o.sql,
                    "final_sql": o.final_sql,
                    "action": a.kind if a else None,
                    "effect": a.effect if a else None,
                    "approver": o.approval.approver if o.approval else None,
                    "approval_s": round(o.approval.seconds, 4) if o.approval else None,
                    "supervisor_s": round(o.supervisor_seconds, 5),
                    "seconds": round(o.seconds, 4),
                }
            )
        return o


# --------------------------------------------------------------------------------------------
# SQL helpers
# --------------------------------------------------------------------------------------------


def _aliases(sel: exp.Select) -> dict[str, str]:
    """alias -> table name for the tables in this SELECT's FROM and JOIN clauses."""
    out = {}
    sources = []
    frm = sel.args.get("from_") or sel.args.get("from")  # renamed to from_ in newer sqlglot
    if frm is not None:
        sources.append(frm.this)
    for j in sel.args.get("joins") or []:
        sources.append(j.this)
    for s in sources:
        if isinstance(s, exp.Table):
            out[s.alias_or_name] = s.name
    return out


def _eq_nodes(sel: exp.Select):
    for j in sel.args.get("joins") or []:
        on = j.args.get("on")
        if on is not None:
            yield from on.find_all(exp.EQ)
    w = sel.args.get("where")
    if w is not None:
        for eq in w.find_all(exp.EQ):
            if eq.find_ancestor(exp.Subquery, exp.Select) is sel or eq.find_ancestor(exp.Subquery) is None:
                yield eq


def _equi_preds(sel: exp.Select, aliases: dict[str, str]) -> list[tuple[str, str, str, str]]:
    out = []
    for eq in _eq_nodes(sel):
        lhs, rhs = eq.this, eq.expression
        if (
            isinstance(lhs, exp.Column)
            and isinstance(rhs, exp.Column)
            and lhs.table in aliases
            and rhs.table in aliases
            and lhs.table != rhs.table
        ):
            out.append((lhs.table, lhs.name, rhs.table, rhs.name))
    return out


def _components(nodes: list[str], preds) -> list[set[str]]:
    parent = {n: n for n in nodes}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, _, b, _ in preds:
        if a in parent and b in parent:
            parent[find(a)] = find(b)
    groups: dict[str, set[str]] = {}
    for n in nodes:
        groups.setdefault(find(n), set()).add(n)
    return sorted(groups.values(), key=lambda g: nodes.index(sorted(g, key=nodes.index)[0]))


def _eq(a: str, ac: str, b: str, bc: str) -> exp.EQ:
    return exp.EQ(this=exp.column(ac, table=a), expression=exp.column(bc, table=b))


def _attach_to_join(sel: exp.Select, alias: str, pred: exp.Expression) -> bool:
    """Put pred on the JOIN that introduces alias (turning a CROSS or comma join into an inner join)."""
    for j in sel.args.get("joins") or []:
        if isinstance(j.this, exp.Table) and j.this.alias_or_name == alias:
            on = j.args.get("on")
            j.set("on", pred if on is None else exp.and_(on, pred))
            if (j.args.get("kind") or "").upper() == "CROSS":
                j.set("kind", None)
            return True
    return False


def _stem(table: str) -> str:
    return table[:-1] if table.endswith("s") else table


def _is_own_key(table: str, col: str) -> bool:
    return col == f"{_stem(table)}_id"


def _less_selective(g: JoinGraph, ta: str, ac: str, tb: str, bc: str, best: JoinEdge) -> bool:
    for e in g.keys(ta, tb):
        if (e.left_col, e.right_col) == (ac, bc):
            return (e.parent_rows or 0) * 10 < (best.parent_rows or 0) or (
                _is_direct(best) and not _is_direct(e)
            )
    return True
