"""`tangier connect ...` — how this machine reaches an environment's cluster.

`show` tells the deploy action, and Maelstrom, which method an environment
uses and which AWS profile applies. `open` opens an `aws-ssm` environment's
tunnel, for that action and for a person at a laptop breaking glass, and
reuses a live one. `close` stops it.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile

from tangier.commands.args import runner_for
from tangier.config import AwsSsmEnv, Config
from tangier.connect import ConnectError, applied_profile, close_tunnel, connect_method, github_outputs, open_tunnel


def cmd_show(config: Config, args: argparse.Namespace) -> int:
    for line in github_outputs(config, args.env):
        print(line)
    return 0


def _fixed_dir(env: str) -> str:
    return os.path.join(os.path.expanduser("~"), ".kube", "tangier", env)


def _aws_ssm(config: Config, env: str, verb: str) -> AwsSsmEnv:
    connect = connect_method(config, env)
    if connect != "aws-ssm":
        raise ConnectError(f"`{env}` connects by {connect}, not aws-ssm — there is no tunnel to {verb}")
    return config.aws_ssm.envs[env]


def cmd_open(config: Config, args: argparse.Namespace) -> int:
    settings = _aws_ssm(config, args.env, "open")
    # In CI, a new directory each time, so a job never reuses a tunnel.
    runner_temp = os.environ.get("RUNNER_TEMP")
    if args.dir:
        workdir, stop = args.dir, f"tangier connect close {args.env} --dir {args.dir}"
    elif runner_temp:
        workdir = tempfile.mkdtemp(prefix=f"tangier-connect-{args.env}.", dir=runner_temp)
        stop = None
    else:
        workdir, stop = _fixed_dir(args.env), f"tangier connect close {args.env}"
    kubeconfig, pid = open_tunnel(
        runner_for(args, echo=False),
        settings,
        workdir,
        profile=applied_profile(settings, os.environ),
        owner_pid=args.owner_pid,
    )
    hint = f"`{stop}`" if stop else f"`kill -- -{pid}`"
    print(f"tangier connect: the tunnel runs as process group {pid}; stop it with {hint}", file=sys.stderr)
    print(kubeconfig)
    return 0


def cmd_close(config: Config, args: argparse.Namespace) -> int:
    settings = _aws_ssm(config, args.env, "close")
    pid = close_tunnel(runner_for(args, echo=False), settings, args.dir or _fixed_dir(args.env))
    if pid is None:
        print(f"tangier connect: no tunnel was open for `{args.env}`", file=sys.stderr)
    else:
        print(f"tangier connect: stopped the tunnel for `{args.env}` (process group {pid})", file=sys.stderr)
    return 0


def add_parsers(sub: argparse._SubParsersAction) -> None:
    cn = sub.add_parser("connect", help="reach an environment's cluster by its configured method")
    cnsub = cn.add_subparsers(dest="cmd", required=True)

    sp = cnsub.add_parser("show", help="print the environment's connection method as $GITHUB_OUTPUT lines")
    _ = sp.add_argument("env", help="environment name from [deploy.<env>] or [aws-ssm.<env>]")
    sp.set_defaults(func=cmd_show)

    op = cnsub.add_parser(
        "open",
        help="open an aws-ssm environment's tunnel, then print the path of a kubeconfig that uses it",
    )
    _ = op.add_argument("env", help="environment name from [deploy.<env>] or [aws-ssm.<env>]")
    _ = op.add_argument(
        "--dir",
        help="where to write the kubeconfig and session log (default: a new dir under $RUNNER_TEMP, "
        "else ~/.kube/tangier/<env>)",
    )
    _ = op.add_argument(
        "--owner-pid",
        type=int,
        metavar="PID",
        help="stop the tunnel soon after this process exits, such as `$$` for the calling shell "
        "(default: it runs until `close`); a reused tunnel keeps its first owner",
    )
    op.set_defaults(func=cmd_open)

    cl = cnsub.add_parser("close", help="stop the tunnel `open` started for an aws-ssm environment")
    _ = cl.add_argument("env", help="environment name from [deploy.<env>] or [aws-ssm.<env>]")
    _ = cl.add_argument("--dir", help="the directory `open` was given (default: ~/.kube/tangier/<env>)")
    cl.set_defaults(func=cmd_close)
