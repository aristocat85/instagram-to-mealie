#!/usr/bin/env python3
"""Standalone CLI helper to reset FAILED_PERMANENT posts back to PENDING."""

from __future__ import annotations

import sys
from collections.abc import Sequence

from instagram_to_mealie import cli

_GLOBAL_VALUE_FLAGS = ("--options-path", "--env-file")
_GLOBAL_VALUE_PREFIXES = tuple(f"{flag}=" for flag in _GLOBAL_VALUE_FLAGS)
_GLOBAL_BOOLEAN_FLAGS = frozenset({"--no-env-file"})


def _partition_args(raw_args: Sequence[str]) -> tuple[list[str], list[str], bool]:
    """Partition global CLI flags from `reset-failed` subcommand arguments.

    Returns ``(global_args, subcommand_args, has_dangling_global_flag)``.
    """
    global_args: list[str] = []
    subcommand_args: list[str] = []

    index = 0
    total = len(raw_args)
    while index < total:
        token = raw_args[index]
        if token == "--":
            subcommand_args.extend(raw_args[index:])
            break

        if token in _GLOBAL_VALUE_FLAGS:
            global_args.append(token)
            if index + 1 >= total:
                return global_args, subcommand_args, True
            global_args.append(raw_args[index + 1])
            index += 2
            continue

        if token.startswith(_GLOBAL_VALUE_PREFIXES) or token in _GLOBAL_BOOLEAN_FLAGS:
            global_args.append(token)
        else:
            subcommand_args.append(token)
        index += 1

    return global_args, subcommand_args, False


def main(argv: Sequence[str] | None = None) -> int:
    """Delegate to `instagram-to-mealie reset-failed` with flags accepted in any order."""
    raw_args = list(argv) if argv is not None else sys.argv[1:]
    global_args, subcommand_args, has_dangling_global_flag = _partition_args(raw_args)
    if has_dangling_global_flag:
        # Omit "reset-failed" so argparse reports the missing value instead of consuming it.
        return cli.main(global_args)
    return cli.main([*global_args, "reset-failed", *subcommand_args])


if __name__ == "__main__":
    raise SystemExit(main())
