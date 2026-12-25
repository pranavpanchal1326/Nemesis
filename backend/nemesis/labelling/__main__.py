"""Operator CLI for labels and frozen datasets.

    python -m nemesis.labelling status --tenant T
    python -m nemesis.labelling build  <kind> --tenant T --actor X --reason "<why>"
    python -m nemesis.labelling list   --tenant T
    python -m nemesis.labelling verify <kind> <version> --tenant T
    python -m nemesis.labelling export <kind> <version> --tenant T

Usually reached as ``nem labels <args>``. ``status`` shows what would be frozen
now and why anything was left out. ``export`` prints one JSON example per line
and refuses a version that fails ``verify``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from nemesis.db.models.labelling import TrainingDataset
from nemesis.db.session import dispose_engine, session_scope
from nemesis.labelling import datasets
from nemesis.labelling.labels import LabelKind
from nemesis.tenancy.context import tenant_scope


def _emit(line: str = "") -> None:
    sys.stdout.write(line + "\n")


def _counts(values: Counter[str] | dict[str, object]) -> str:
    return ", ".join(f"{name} {values[name]}" for name in sorted(values)) or "none"


def _line(dataset: TrainingDataset) -> str:
    return (
        f"{dataset.kind} v{dataset.version}  {dataset.example_count} example(s)  "
        f"up to {dataset.as_of.isoformat()}  {dataset.rules_version}  "
        f"{dataset.content_hash[:16]}"
    )


async def _status(session: AsyncSession, args: argparse.Namespace) -> int:
    for kind in LabelKind:
        found = await datasets.read_labels(
            session, tenant_id=args.tenant, kind=kind, as_of=datetime.now(tz=UTC)
        )
        _emit(f"{kind.value}: {len(found.examples)} label(s)")
        _emit(f"  answers:  {_counts(Counter(e.label for e in found.examples))}")
        _emit(f"  split:    {_counts(Counter(e.split.value for e in found.examples))}")
        _emit(f"  left out: {_counts(dict(found.unusable))}")
    return 0


async def _build(session: AsyncSession, args: argparse.Namespace) -> int:
    built = await datasets.build(
        session,
        tenant_id=args.tenant,
        kind=LabelKind(args.kind),
        built_by=args.actor,
        reason=args.reason,
        as_of=args.as_of,
    )
    _emit(_line(built.dataset))
    if not built.is_new:
        _emit("Nothing has changed since this version, so no new one was made.")
        return 0
    change = await datasets.change_from_parent(
        session, tenant_id=args.tenant, dataset=built.dataset
    )
    if change is not None:
        _emit(
            f"Since the version before: {change.added} added, {change.removed} removed, "
            f"{change.relabelled} relabelled"
        )
    return 0


async def _list(session: AsyncSession, args: argparse.Namespace) -> int:
    found = await datasets.list_datasets(session, tenant_id=args.tenant)
    for dataset in found:
        _emit(f"{_line(dataset)}  {dataset.built_by}: {dataset.reason}")
    if not found:
        _emit("No datasets yet.")
    return 0


async def _verify(session: AsyncSession, args: argparse.Namespace) -> int:
    dataset = await datasets.get(
        session, tenant_id=args.tenant, kind=LabelKind(args.kind), version=args.version
    )
    result = await datasets.verify(session, tenant_id=args.tenant, dataset=dataset)
    _emit(_line(dataset))
    _emit(f"  examples unchanged:     {'yes' if result.intact else 'NO'}")
    _emit(f"  events that differ:     {result.mismatched_events}")
    _emit(f"  events not in the log:  {result.missing_events}")
    return 0 if result.ok else 1


async def _export(session: AsyncSession, args: argparse.Namespace) -> int:
    dataset = await datasets.get(
        session, tenant_id=args.tenant, kind=LabelKind(args.kind), version=args.version
    )
    if not (await datasets.verify(session, tenant_id=args.tenant, dataset=dataset)).ok:
        raise datasets.DatasetError(
            f"{dataset.kind} v{dataset.version} no longer matches what was recorded when it "
            "was built, so it was not exported; run verify for the detail"
        )
    for row in await datasets.examples(session, tenant_id=args.tenant, dataset_id=dataset.id):
        _emit(json.dumps(datasets.as_json(row), sort_keys=True, ensure_ascii=False))
    return 0


_COMMANDS = {
    "status": _status,
    "build": _build,
    "list": _list,
    "verify": _verify,
    "export": _export,
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nem labels", description="Labels and frozen datasets.")
    sub = parser.add_subparsers(dest="command", required=True)
    kinds = [kind.value for kind in LabelKind]

    for name, help_text in (
        ("status", "Show the labels that exist now, and what was left out"),
        ("build", "Freeze one kind of label as its next version"),
        ("list", "Show every version"),
        ("verify", "Check a version against its hash and the event log"),
        ("export", "Print a version as one JSON example per line"),
    ):
        command = sub.add_parser(name, help=help_text)
        if name in ("build", "verify", "export"):
            command.add_argument("kind", choices=kinds)
        if name in ("verify", "export"):
            command.add_argument("version", type=int)
        command.add_argument("--tenant", required=True, type=uuid.UUID)
        if name == "build":
            command.add_argument("--actor", required=True, help="Who is building it")
            command.add_argument("--reason", required=True, help="What it is for")
            command.add_argument(
                "--as-of",
                type=datetime.fromisoformat,
                help="Ignore anything recorded after this time, e.g. 2026-12-01T00:00:00+00:00",
            )
    return parser


async def _run(args: argparse.Namespace) -> int:
    try:
        async with session_scope() as session:
            with tenant_scope(args.tenant):
                return await _COMMANDS[args.command](session, args)
    except datasets.DatasetError as exc:
        sys.stderr.write(f"[FAIL] {exc}\n")
        return 1
    finally:
        await dispose_engine()


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_run(_parser().parse_args(argv)))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
