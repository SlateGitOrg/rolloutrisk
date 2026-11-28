"""Command line entry point: ``rolloutrisk diff OLD_DIR NEW_DIR``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from .engine import analyze
from .load import LoadError, load_release
from .model import FAIL_CLASSES
from .report import exit_code, to_json, to_markdown


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rolloutrisk", description="Predict what a Kubernetes release will do."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    diff = sub.add_parser("diff", help="compare two directories of rendered manifests")
    diff.add_argument("old_dir")
    diff.add_argument("new_dir")
    diff.add_argument("--format", choices=["md", "json"], default="md")
    diff.add_argument(
        "--fail-on",
        action="append",
        choices=sorted(FAIL_CLASSES),
        default=[],
        help="exit with code 2 when a finding of this class is present (repeatable)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        analysis = analyze(load_release(args.old_dir), load_release(args.new_dir))
    except LoadError as exc:
        print(f"rolloutrisk: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(to_json(analysis) if args.format == "json" else to_markdown(analysis))
    return exit_code(analysis, args.fail_on)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
