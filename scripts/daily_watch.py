#!/usr/bin/env python
"""User-readable CLI for M3-A independent daily watch lists.

Thin inspection and formatting shell over ``modules/recommendation/backend/watch.py``, ``recipes.py`` and
``store.py``. Implements no factor or readiness business logic of its own, never connects to the production Host,
and never triggers data collection.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modules.recommendation.backend.domain import Channel  # noqa: E402
from modules.recommendation.backend.recipes import get_recipe, list_recipes  # noqa: E402
from modules.recommendation.backend.store import Store  # noqa: E402
from modules.recommendation.backend.watch import render_watch_markdown, watch_detail  # noqa: E402


def _cmd_recipes(args: argparse.Namespace) -> int:
    if args.recipe_id:
        spec = get_recipe(args.recipe_id).specification()
        spec["recipeDigest"] = get_recipe(args.recipe_id).digest()
        print(json.dumps(spec, indent=2, ensure_ascii=False))
        return 0
    print(json.dumps(list_recipes(), indent=2, ensure_ascii=False))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    with Store(Path(args.db)) as store:
        rows = store.query_history(
            args.workspace,
            binding_id=args.binding_id,
            date_from=date.fromisoformat(args.date_from) if args.date_from else None,
            date_to=date.fromisoformat(args.date_to) if args.date_to else None,
            channel=Channel.WATCH.value,
            mode=args.mode,
            limit=args.limit,
        )
    if args.format == "json":
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    print("| 交易日 | 模式 | 状态 | TopN | 全榜数 | 快照 ID | 修订 |")
    print("|---|---|---|---:|---:|---|---:|")
    for row in rows:
        print(f"| `{row['sessionDate']}` | `{row['mode']}` | `{row['outcome']}` | "
              f"{row['targetCounts']} | {row['rankingCount']} | `{row['snapshotId'][:12]}` | #{row['revisionNo']} |")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    with Store(Path(args.db)) as store:
        snapshot_id = args.snapshot_id
        if not snapshot_id:
            if not args.date:
                raise SystemExit("Pass --snapshot-id or --date YYYY-MM-DD")
            day = date.fromisoformat(args.date)
            matches = store.query_history(
                args.workspace, binding_id=args.binding_id,
                date_from=day, date_to=day, channel=Channel.WATCH.value, mode=args.mode, limit=50,
            )
            if not matches:
                raise SystemExit(f"No watch snapshot found for {args.date}")
            snapshot_id = matches[-1]["snapshotId"]
        detail = watch_detail(store, args.workspace, snapshot_id)
    wrapped = {
        "status": "published",
        "published": True,
        "reused": False,
        "snapshotId": detail["snapshotId"],
        "revisionNo": detail["revisionNo"],
        "manifestId": detail["manifestId"],
        "payload": detail["payload"],
    }
    output = (json.dumps(wrapped, indent=2, ensure_ascii=False)
              if args.format == "json" else render_watch_markdown(wrapped))
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
    else:
        print(output)
    return 0


def _cmd_render(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    rendered = render_watch_markdown(data)
    if args.out:
        Path(args.out).write_text(rendered, encoding="utf-8")
    else:
        print(rendered)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and render M3-A daily watch lists.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_rec = sub.add_parser("recipes", help="Show registered daily watch recipes.")
    p_rec.add_argument("--recipe-id", default=None)
    p_rec.set_defaults(func=_cmd_recipes)

    p_list = sub.add_parser("list", help="List stored daily watch snapshots in a recommendation SQLite store.")
    p_list.add_argument("--db", required=True)
    p_list.add_argument("--workspace", required=True)
    p_list.add_argument("--binding-id", default=None)
    p_list.add_argument("--mode", default="replay")
    p_list.add_argument("--date-from", default=None)
    p_list.add_argument("--date-to", default=None)
    p_list.add_argument("--limit", type=int, default=200)
    p_list.add_argument("--format", choices=("markdown", "json"), default="markdown")
    p_list.set_defaults(func=_cmd_list)

    p_show = sub.add_parser("show", help="Show one stored daily watch list as Markdown or JSON.")
    p_show.add_argument("--db", required=True)
    p_show.add_argument("--workspace", required=True)
    p_show.add_argument("--binding-id", default=None)
    p_show.add_argument("--mode", default="replay")
    p_show.add_argument("--date", default=None)
    p_show.add_argument("--snapshot-id", default=None)
    p_show.add_argument("--format", choices=("markdown", "json"), default="markdown")
    p_show.add_argument("--out", default=None)
    p_show.set_defaults(func=_cmd_show)

    p_ren = sub.add_parser("render", help="Render a saved daily watch result JSON file to Markdown.")
    p_ren.add_argument("--input", required=True)
    p_ren.add_argument("--out", default=None)
    p_ren.set_defaults(func=_cmd_render)

    parsed = parser.parse_args(argv)
    return int(parsed.func(parsed))


if __name__ == "__main__":
    raise SystemExit(main())
