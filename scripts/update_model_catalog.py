#!/usr/bin/env python3
"""On-demand Azure Foundry model catalog refresh CLI.

Discovers live Foundry deployments (GA v1 with 2023-03-15-preview fallback),
queries the unauthenticated Microsoft Foundry Model Registry for context/output
limits, prunes removed deployments, and runs empirical thinking-level probes.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any, Sequence

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Refresh the durable Azure Foundry model catalog on demand.",
    )
    parser.add_argument(
        "--connection",
        default="",
        help="Optional connection id or name (e.g. openai-compatible@azure-openai or azure-anthropic).",
    )
    parser.add_argument(
        "--model",
        default="",
        help="Optional model route or deployment id to refresh without pruning other deployments.",
    )
    parser.add_argument(
        "--no-probe",
        action="store_true",
        help="Skip empirical thinking-level probes (metadata + registry limits only).",
    )
    parser.add_argument(
        "--force-probe",
        action="store_true",
        help="Re-run thinking-level probes even for deployments with existing ok probe results.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="HTTP timeout in seconds per request (default: 20.0).",
    )
    parser.add_argument(
        "--drive-root",
        default="",
        help="Optional data directory root (defaults to canonical_evidence_root()).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print raw JSON result instead of a human-readable summary.",
    )
    return parser


def _format_summary(result: dict[str, Any]) -> str:
    lines: list[str] = []
    origins = result.get("origins") or []
    if not origins:
        lines.append("No configured Azure Foundry connections matched.")
        return "\n".join(lines)
    for item in origins:
        lines.append(
            f"Origin: {item['origin']} (region={item.get('region') or 'unknown'}, "
            f"discovered={item['discovered']}, probed={item['probed']}, "
            f"preserved_probes={item['preserved_probes']})"
        )
        if item.get("pruned"):
            lines.append(f"  Pruned: {', '.join(item['pruned'])}")
        for dep_id, dep in sorted((item.get("deployments") or {}).items()):
            ctx = dep.get("context_window") or 0
            out = dep.get("max_output_tokens") or 0
            efforts = dep.get("reasoning_efforts")
            efforts_str = ",".join(efforts) if isinstance(efforts, list) and efforts else "-"
            lines.append(
                f"  - {dep_id} ({dep.get('model_name') or dep_id} {dep.get('model_version') or ''}): "
                f"ctx={ctx:,} out={out:,} efforts=[{efforts_str}]"
            )
        for err in item.get("errors") or []:
            lines.append(f"  ! {err}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    from ouroboros.capability_evidence import canonical_evidence_root
    from ouroboros.config import load_settings
    from ouroboros.foundry_model_catalog import refresh_foundry_catalog

    drive_root = pathlib.Path(args.drive_root) if args.drive_root else canonical_evidence_root()
    settings = load_settings(migrate=False)
    result = refresh_foundry_catalog(
        drive_root,
        settings=settings,
        connection=args.connection,
        model=args.model,
        probe_thinking=not args.no_probe,
        force_probe=args.force_probe,
        timeout=args.timeout,
    )
    if args.as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(_format_summary(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
