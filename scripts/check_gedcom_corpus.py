#!/usr/bin/env python3
"""Validate the committed GEDCOM corpus manifest, hashes, and privacy review."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests"))

from support.corpus import check_corpus  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail on any manifest, hash, license, or privacy problem",
    )
    args = parser.parse_args()
    problems = check_corpus(strict=args.strict)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    print("GEDCOM corpus checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())