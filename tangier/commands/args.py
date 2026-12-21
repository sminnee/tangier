"""What the command modules share: the flags of the `changemap` and `gate` parsers, and the runner a command uses."""

from __future__ import annotations

import argparse

from tangier.runner import Runner, Subprocess


def add_diff_args(p: argparse.ArgumentParser, *, head: bool = True) -> None:
    """`--base`, and `--head` unless the command keys the working tree."""
    _ = p.add_argument("--base", default="origin/main")
    if head:
        _ = p.add_argument("--head", default="HEAD")


def add_full(
    p: argparse.ArgumentParser, help: str = "answer as if every tag changed; reads no diff, so --base is ignored"
) -> None:
    _ = p.add_argument("--full", action="store_true", help=help)


def runner_for(args: argparse.Namespace, *, echo: bool) -> Runner:
    """The test's `args.runner`, else a subprocess runner. `echo` prints each command to stderr."""
    return getattr(args, "runner", None) or Subprocess(echo=echo)
