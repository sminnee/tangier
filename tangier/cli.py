"""tangier CLI."""

from __future__ import annotations

import argparse
import os
import sys

import tangier
from tangier.commands import changemap_cmds, connect_cmds, deploy_cmds, gate_cmds, image_cmds, tailnet_cmds
from tangier.commands.args import add_diff_args, add_full
from tangier.config import Config, ConfigError, read_config, read_config_with_local
from tangier.connect import ConnectError, NeedsLogin
from tangier.deploy import DeployError
from tangier.gate import GateError
from tangier.git import GitError
from tangier.image import ImageError
from tangier.runner import Runner
from tangier.tailnet import TailnetError

# The config lives in the repo tangier runs from — each project carries its own
# pipeline.toml at its root. TANGIER_CONFIG lets the parity harness point both
# implementations at the same file without copying or symlinking it.
DEFAULT_CONFIG = os.environ.get("TANGIER_CONFIG") or "pipeline.toml"

# Groups that merge `<stem>.local.toml`; see skills/tangier/reference/pipeline-toml.md.
LOCAL_CONFIG_GROUPS = frozenset({"image", "deploy", "connect"})


def cli_main() -> None:
    """Console-script entry point."""
    raise SystemExit(main())


def main(argv: list[str] | None = None, *, runner: Runner | None = None) -> int:
    """Run one command. `runner` replaces the subprocess seam, for tests."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    # The arguments as given, so a gate job can run the same command again.
    args.argv = list(sys.argv[1:] if argv is None else argv)
    if runner is not None:
        args.runner = runner
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    try:
        if args.group in LOCAL_CONFIG_GROUPS:
            config, local_path = read_config_with_local(args.config)
            if local_path:
                print(f"tangier: applying local overrides from {local_path}", file=sys.stderr)
        else:
            config = read_config(args.config)
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except FileNotFoundError as e:
        # A repo with no images and no deploy environments still wants the
        # tailnet preflight — k8s-cluster is helm and kubectl, and a config
        # file there would describe nothing. The machine-wide job commands
        # (`gate status --all`, `gate cancel`) read only the job queue, so
        # they run from anywhere. Every other command needs the config to
        # mean anything. `config_optional` may be a predicate on the args.
        optional = getattr(args, "config_optional", False)
        if callable(optional):
            optional = optional(args)
        if not optional:
            print(f"config error: {e}", file=sys.stderr)
            return 2
        config = Config()
    try:
        return args.func(config, args) or 0
    except ConfigError as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2
    except NeedsLogin as e:
        # Maelstrom reads the last line, not the readable error above it.
        print(f"error: {e}", file=sys.stderr)
        print(f"tangier connect: needs-login profile={e.profile}", file=sys.stderr)
        return 3
    except (ImageError, DeployError, TailnetError, ConnectError, GateError, GitError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


def _add_no_expand(p: argparse.ArgumentParser) -> None:
    _ = p.add_argument(
        "--no-expand",
        action="store_true",
        help="don't expand matched tags via depends (debug)",
    )


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tangier",
        description="smart CI for monorepos: change-scoped tests, local gate reuse, content-addressed builds",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _ = p.add_argument("--version", action="version", version=f"%(prog)s {tangier.__version__}")
    _ = p.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help=f"path to TOML config (default: {DEFAULT_CONFIG})",
    )
    sub = p.add_subparsers(dest="group")
    _add_changemap_parser(sub)
    image_cmds.add_parsers(sub)
    deploy_cmds.add_parsers(sub)
    tailnet_cmds.add_parsers(sub)
    connect_cmds.add_parsers(sub)
    gate_cmds.add_parsers(sub)
    return p


def _add_changemap_parser(sub: argparse._SubParsersAction) -> None:
    cm = sub.add_parser("changemap", help="which parts of the repo does this diff touch?")
    cmsub = cm.add_subparsers(dest="cmd", required=True)

    lp = cmsub.add_parser("list", help="print all tags and their globs")
    _ = lp.add_argument(
        "--graph",
        action="store_true",
        help="print each tag with its depends entries indented underneath",
    )
    lp.set_defaults(func=changemap_cmds.cmd_list)

    sp = cmsub.add_parser("sha", help="git-tree content hash for a SHA bucket")
    _ = sp.add_argument("bucket", nargs="?")
    _ = sp.add_argument("--all", action="store_true")
    _ = sp.add_argument("--github-notice", action="store_true")
    _ = sp.add_argument("--head", default="HEAD", help="git ref to hash at (default: HEAD)")
    sp.set_defaults(func=changemap_cmds.cmd_sha)

    ip = cmsub.add_parser("items", help="project the expanded changed set into a named item list")
    _ = ip.add_argument("name", help="items name (e.g. `unittest`, `e2e`)")
    add_diff_args(ip)
    _add_no_expand(ip)
    add_full(ip)
    ip.set_defaults(func=changemap_cmds.cmd_items)

    li = cmsub.add_parser(
        "list-ignored",
        help="list changed files in the diff that matched no tag — sanity-check helper",
    )
    add_diff_args(li)
    li.set_defaults(func=changemap_cmds.cmd_list_ignored)

    ep = cmsub.add_parser("explain", help="show modified tags, dependents, and resulting CI invocations")
    add_diff_args(ep)
    _add_no_expand(ep)
    add_full(ep)
    _ = ep.add_argument(
        "--files",
        action="append",
        metavar="GROUP=CSV",
        help="csv of changed files for a file-set group, forwarded into that runner's --files arg (repeatable)",
    )
    ep.set_defaults(func=_explain_with_files)

    bm = cmsub.add_parser(
        "build-matrix",
        help="emit the buildable buckets this diff touches, as a JSON array for a build matrix",
    )
    add_diff_args(bm)
    _add_no_expand(bm)
    add_full(bm)
    _ = bm.add_argument(
        "--missing", action="store_true", help="keep only buckets whose tag the registry lacks (needs regctl)"
    )
    bm.set_defaults(func=changemap_cmds.cmd_build_matrix)

    gp = cmsub.add_parser(
        "github-outputs",
        help="emit the answer set (SHAs, items, touched, file-sets) as $GITHUB_OUTPUT lines",
    )
    add_diff_args(gp)
    _add_no_expand(gp)
    add_full(gp)
    gp.set_defaults(func=changemap_cmds.cmd_github_outputs)


def _explain_with_files(config, args: argparse.Namespace) -> int:
    """Validate `--files GROUP=CSV` before running explain, so a malformed pair exits 2."""
    try:
        args.files_map = changemap_cmds.parse_files_args(args.files)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return changemap_cmds.cmd_explain(config, args)
