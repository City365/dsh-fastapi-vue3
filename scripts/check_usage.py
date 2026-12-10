"""Print per-turn token usage for real sessions and verify the folds agree.

Every session under the data home is opened through the real store, folded
through :mod:`dsh.llm.token_meter`, and cross-checked: the per-turn buckets must
reproduce the session totals, each turn total must be the sum of its own
disjoint buckets, and the measured surface must match the session's own surface
node list. A mismatch is a port defect, so the script exits non-zero.

Usage: ``python scripts/check_usage.py [HOME]``. The home is the directory that
holds ``sessions/`` (``sessions/<id>/session.v4.jsonl``); it defaults to
``$DSH_HOME`` and then to the first ``.dsh-home`` found beside the checkout.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from dsh.core.session import Session  # noqa: E402
from dsh.llm.token_meter import TokenMeter, session_usage  # noqa: E402
from dsh.session.persistence_jsonl import JsonlSessionStore  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


def candidate_homes() -> list[Path]:
    """List the data homes this checkout may hold sessions in.

    :returns: candidate roots, most specific first.
    """
    homes: list[Path] = []
    configured = os.environ.get("DSH_HOME")
    if configured:
        homes.append(Path(configured))
    homes.extend([Path.cwd() / ".dsh-home", REPO_ROOT / "backend" / ".dsh-home", REPO_ROOT / ".dsh-home"])
    return homes


def resolve_home(argv: list[str]) -> Path | None:
    """Resolve the data home to inspect.

    :param argv: process arguments after the script name.
    :returns: the chosen home, or ``None`` when no candidate holds sessions.
    """
    if argv:
        return Path(argv[0])
    for home in candidate_homes():
        if (home / "sessions").is_dir():
            return home
    return None


def assistant_requests(session: Session) -> dict[int, int]:
    """Recount billable settlements per turn straight from the log.

    :param session: session to read.
    :returns: turn index to the number of ``assistant/message`` events that
        reported usage.
    """
    counts: dict[int, int] = {}
    current = 0
    for event in session.events:
        event_type = getattr(event, "type", "")
        data = getattr(event, "data", None)
        if event_type == "turn/start":
            turn = getattr(data, "turn", None)
            if isinstance(turn, int):
                current = turn
            continue
        if event_type != "assistant/message" or getattr(data, "usage", None) is None:
            continue
        turn = getattr(data, "turn", None)
        key = turn if isinstance(turn, int) else current
        counts[key] = counts.get(key, 0) + 1
    return counts


def check_session(session_id: str, session: Session) -> list[str]:
    """Fold one session and report every inconsistency.

    :param session_id: session identity, for the report.
    :param session: the opened session.
    :returns: failure descriptions; empty when the folds agree.
    """
    usage = session_usage(session)
    failures: list[str] = []

    summed = {
        "input": sum(turn.input_tokens for turn in usage.turns),
        "cacheRead": sum(turn.cache_read_tokens for turn in usage.turns),
        "cacheWrite": sum(turn.cache_write_tokens for turn in usage.turns),
        "output": sum(turn.output_tokens for turn in usage.turns),
        "total": sum(turn.total_tokens for turn in usage.turns),
    }
    actual = {
        "input": usage.input_tokens,
        "cacheRead": usage.cache_read_tokens,
        "cacheWrite": usage.cache_write_tokens,
        "output": usage.output_tokens,
        "total": usage.total_tokens,
    }
    for name, value in summed.items():
        if value != actual[name]:
            failures.append(f"{session_id}: {name} total {actual[name]} != per-turn sum {value}")

    for turn in usage.turns:
        bucket_sum = (
            turn.input_tokens + turn.cache_read_tokens + turn.cache_write_tokens + turn.output_tokens
        )
        if bucket_sum != turn.total_tokens:
            failures.append(
                f"{session_id}: turn {turn.turn} total {turn.total_tokens} != disjoint bucket sum {bucket_sum}"
            )

    expected_requests = assistant_requests(session)
    for turn in usage.turns:
        if turn.requests != expected_requests.get(turn.turn, 0):
            failures.append(
                f"{session_id}: turn {turn.turn} requests {turn.requests} != "
                f"{expected_requests.get(turn.turn, 0)} billed settlements"
            )

    expected_saved = max(0, usage.compaction_shadowed_tokens - usage.compaction_summary_tokens)
    if usage.compaction_saved_tokens != expected_saved:
        failures.append(
            f"{session_id}: saved tokens {usage.compaction_saved_tokens} != {expected_saved}"
        )

    measurement = TokenMeter().measure(session)
    node_sum = sum(node.tokens for node in measurement.nodes)
    if node_sum != measurement.surface_tokens:
        failures.append(
            f"{session_id}: surface tokens {measurement.surface_tokens} != node sum {node_sum}"
        )
    if measurement.total_tokens != max(0, measurement.baseline_tokens + measurement.surface_delta_tokens):
        failures.append(f"{session_id}: total {measurement.total_tokens} is not the clamped baseline plus delta")
    logged = list(session.surface_nodes())
    if [node.seq for node in measurement.nodes] != logged:
        failures.append(f"{session_id}: measured nodes disagree with the session surface")
    return failures


def format_rows(session_id: str, session: Session) -> list[str]:
    """Render one session's usage table.

    :param session_id: session identity.
    :param session: the opened session.
    :returns: printable lines.
    """
    usage = session_usage(session)
    measurement = TokenMeter().measure(session)
    pressure = TokenMeter().context_pressure(session)
    cost = "—" if usage.cost_usd is None else f"${usage.cost_usd:.6f}"
    window = "—" if pressure.context_window is None else str(pressure.context_window)

    lines = [
        f"session {session_id}",
        f"  turns={len(usage.turns)} requests={sum(turn.requests for turn in usage.turns)} "
        f"input={usage.input_tokens} cacheRead={usage.cache_read_tokens} "
        f"cacheWrite={usage.cache_write_tokens} output={usage.output_tokens} "
        f"total={usage.total_tokens} cost={cost}",
        f"  measure: totalTokens={measurement.total_tokens} surfaceTokens={measurement.surface_tokens} "
        f"baseline={measurement.baseline_kind}:{measurement.baseline_tokens} "
        f"delta={measurement.surface_delta_tokens} nodes={len(measurement.nodes)} "
        f"logRevision={measurement.log_revision}",
        f"  pressure: pressureTokens={pressure.pressure_tokens if pressure.pressure_tokens is not None else '—'} "
        f"contextWindow={window}",
    ]
    if usage.compaction_count:
        lines.append(
            f"  compaction: count={usage.compaction_count} shadowed={usage.compaction_shadowed_tokens} "
            f"summary={usage.compaction_summary_tokens} saved={usage.compaction_saved_tokens}"
        )
    lines.append("    turn  requests     input  cacheRead cacheWrite    output     total       cost")
    for turn in usage.turns:
        turn_cost = "—" if turn.cost_usd is None else f"${turn.cost_usd:.6f}"
        lines.append(
            f"    {turn.turn:>4}  {turn.requests:>8}  {turn.input_tokens:>8}  {turn.cache_read_tokens:>9} "
            f"{turn.cache_write_tokens:>10}  {turn.output_tokens:>8}  {turn.total_tokens:>8}  {turn_cost:>10}"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    """Inspect every stored session and report inconsistencies.

    :param argv: process arguments after the script name.
    :returns: 0 when every fold agrees, 1 when any session is inconsistent.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    home = resolve_home(arguments)
    if home is None:
        print("no data home with sessions/ found; pass HOME or set DSH_HOME")
        return 0
    sessions_dir = home / "sessions"
    if not sessions_dir.is_dir():
        print(f"{home}: no sessions/ directory")
        return 0

    store = JsonlSessionStore(sessions_dir)
    summaries = store.list(limit=1000)
    print(f"home: {home}")
    if not summaries:
        print(f"{home}: no stored sessions")
        return 0

    failures: list[str] = []
    for summary in summaries:
        session = store.open(summary.id)
        if session is None:
            failures.append(f"{summary.id}: listed but not readable")
            continue
        for line in format_rows(summary.id, session):
            print(line)
        failures.extend(check_session(summary.id, session))

    if failures:
        print(f"\n{len(failures)} usage inconsistency(ies):")
        for failure in failures:
            print(f"  FAIL {failure}")
        return 1
    print(f"\n{len(summaries)} session(s) consistent")
    return 0


if __name__ == "__main__":
    sys.exit(main())
