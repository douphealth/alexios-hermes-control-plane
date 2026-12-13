#!/usr/bin/env python3
"""Is this Temporal server drained, so it can be stopped without losing in-flight work?

Lists the open (Running) workflow executions of one namespace, counted by workflow type, and every
schedule with its paused state. Exits 0 only when no open execution remains; executions of a type
passed with --allow-type are still listed but do not block. Histories are never migrated between
Temporal persistence stores, so whatever is still open on a server that is about to be retired
must finish there first (or be terminated deliberately).

    python scripts/temporal_drain_check.py --address 127.0.0.1:17233 --require-paused-schedules
    # Inside an app container (has temporalio and TEMPORAL_ADDRESS):
    docker compose exec -T worker python - < scripts/temporal_drain_check.py

Exit codes: 0 drained; 1 open executions remain, or a schedule is unpaused while
--require-paused-schedules is given; 2 the server could not be queried.
"""

import argparse
import asyncio
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from temporalio.client import Client

OPEN_QUERY = 'ExecutionStatus = "Running"'
IDS_SHOWN_PER_TYPE = 20


@dataclass
class Snapshot:
    open_ids: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    schedules: list[tuple[str, bool, str]] = field(default_factory=list)  # id, paused, note


def evaluate(
    snapshot: Snapshot, allowed_types: set[str], require_paused: bool
) -> tuple[bool, list[str]]:
    """Report lines and whether the server is drained (pure: no I/O)."""
    counts = Counter({wf_type: len(ids) for wf_type, ids in snapshot.open_ids.items()})
    blocking = sum(n for wf_type, n in counts.items() if wf_type not in allowed_types)
    lines = [f"Open workflow executions: {sum(counts.values())} (blocking: {blocking})"]
    for wf_type, count in sorted(counts.items()):
        tag = "  [allowed]" if wf_type in allowed_types else ""
        lines.append(f"  {wf_type}: {count}{tag}")
        ids = sorted(snapshot.open_ids[wf_type])
        lines.extend(f"    - {wf_id}" for wf_id in ids[:IDS_SHOWN_PER_TYPE])
        if len(ids) > IDS_SHOWN_PER_TYPE:
            lines.append(f"    ... and {len(ids) - IDS_SHOWN_PER_TYPE} more")
    unpaused = [sid for sid, paused, _ in snapshot.schedules if not paused]
    lines.append(f"Schedules: {len(snapshot.schedules)} (unpaused: {len(unpaused)})")
    for schedule_id, paused, note in sorted(snapshot.schedules):
        lines.append(
            f"  {schedule_id}: paused={str(paused).lower()}" + (f"  note={note!r}" if note else "")
        )
    reasons = []
    if blocking:
        reasons.append(f"{blocking} open execution(s)")
    if require_paused and unpaused:
        reasons.append(f"unpaused schedule(s): {', '.join(sorted(unpaused))}")
    lines.append("RESULT: " + ("NOT DRAINED - " + "; ".join(reasons) if reasons else "DRAINED"))
    return not reasons, lines


async def collect(client: Client) -> Snapshot:
    snapshot = Snapshot()
    async for execution in client.list_workflows(OPEN_QUERY):
        snapshot.open_ids[execution.workflow_type].append(execution.id)
    async for entry in await client.list_schedules():
        state = entry.schedule.state if entry.schedule else None
        snapshot.schedules.append(
            (entry.id, bool(state and state.paused), (state.note or "") if state else "")
        )
    return snapshot


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--address",
        default=os.environ.get("TEMPORAL_ADDRESS", "localhost:7233"),
        help="Temporal frontend host:port (default: $TEMPORAL_ADDRESS or localhost:7233)",
    )
    parser.add_argument(
        "--namespace",
        default=os.environ.get("TEMPORAL_NAMESPACE", "default"),
        help="namespace (default: $TEMPORAL_NAMESPACE or default)",
    )
    parser.add_argument(
        "--allow-type",
        action="append",
        default=[],
        metavar="WORKFLOW_TYPE",
        help="workflow type whose open executions do not block (repeatable)",
    )
    parser.add_argument(
        "--require-paused-schedules",
        action="store_true",
        help="also fail while any schedule is unpaused (it could start new executions)",
    )
    return parser.parse_args(argv)


async def main(argv: list[str]) -> int:
    args = parse_args(argv)
    print(f"Temporal drain check: address={args.address} namespace={args.namespace}")
    try:
        # wait_for rather than connect_timeout: also runs on the older SDK of a deployed image.
        client = await asyncio.wait_for(Client.connect(args.address, namespace=args.namespace), 15)
        snapshot = await asyncio.wait_for(collect(client), 60)
    except Exception as exc:  # any failure to query means "unknown", never "drained"
        print(f"ERROR: cannot query Temporal: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    drained, lines = evaluate(snapshot, set(args.allow_type), args.require_paused_schedules)
    print("\n".join(lines))
    return 0 if drained else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
