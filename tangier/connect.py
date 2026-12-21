"""How CI, or a person at a laptop, reaches an environment's cluster.

Only `aws-ssm` needs code here: `open_tunnel` and `close_tunnel`. The deploy
action joins the tailnet itself, and `none` uses the caller's kubeconfig.

`open_tunnel` records the session's process group in `session.pid` in its
directory, so a later `open` there reuses it and `close` stops it. With an
owner, recorded in `owner.pid`, a second process beside the session stops it
once the owner exits.

Every external call goes through the Runner, the port probe included, so each
failure path is testable without AWS.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import sys
from collections.abc import Mapping

from tangier.config import AwsSsmEnv, Config, Connect
from tangier.runner import Runner

# How long the port-forward has to open, in one-second polls.
OPEN_POLLS = 60

# How often the watcher checks that the owner still runs.
OWNER_POLL_SECONDS = 5

# $1 is the owner, $2 the session's process group, $3 the poll interval.
# The loop also ends when the session does, so `close` leaves no watcher behind.
_OWNER_WATCH = """\
while kill -0 "$1" && kill -0 "$2"; do sleep "$3"; done 2>/dev/null
kill -- "-$2" 2>/dev/null
exit 0
"""


class ConnectError(RuntimeError):
    """The connection could not be made. Exits 2."""


class NeedsLogin(ConnectError):
    """The credentials check failed under `profile`. Exits 3, so the caller can log in and retry once.

    A network failure lands here too: tangier does not parse the AWS CLI's
    wording, so a caller must not loop on it.
    """

    def __init__(self, message: str, profile: str) -> None:
        super().__init__(message)
        self.profile = profile


def connect_method(cfg: Config, env: str) -> Connect:
    """How `env` connects: its deploy environment's method, or aws-ssm for a connection-only one."""
    found = cfg.deploy.envs.get(env)
    if found is not None:
        return found.connect
    if env in cfg.aws_ssm.envs:
        return "aws-ssm"
    known = ", ".join(sorted(cfg.deploy.envs)) or "(none configured)"
    connection_only = sorted(set(cfg.aws_ssm.envs) - set(cfg.deploy.envs))
    if connection_only:
        known += f"; connection-only: {', '.join(connection_only)}"
    raise ConnectError(f"no `[deploy.{env}]` or `[aws-ssm.{env}]` in config (known: {known})")


def applied_profile(settings: AwsSsmEnv, environ: Mapping[str, str]) -> str | None:
    """The AWS CLI profile `connect` uses: `AWS_PROFILE`, else none under access keys, else the config's.

    In CI the OIDC step puts access keys in the environment, and a shared
    `[aws-ssm] profile` must not override them.
    """
    if environ.get("AWS_PROFILE"):
        return environ["AWS_PROFILE"]
    if environ.get("AWS_ACCESS_KEY_ID"):
        return None
    return settings.profile


def github_outputs(cfg: Config, env: str, environ: Mapping[str, str] = os.environ) -> list[str]:
    """The `$GITHUB_OUTPUT` lines the deploy action, and Maelstrom, branch on."""
    connect = connect_method(cfg, env)
    lines = [f"connect={connect}"]
    if connect == "aws-ssm":
        settings = cfg.aws_ssm.envs[env]
        lines += [f"aws-role={settings.role}", f"aws-region={settings.region}"]
        profile = applied_profile(settings, environ)
        if profile:
            lines.append(f"aws-profile={profile}")
    return lines


def _log(message: str) -> None:
    print(f"tangier connect: {message}", file=sys.stderr)


def _aws(settings: AwsSsmEnv, profile: str | None, *args: str) -> list[str]:
    return ["aws", *args, "--region", settings.region, *_profile_args(profile)]


def _profile_args(profile: str | None) -> list[str]:
    return ["--profile", profile] if profile else []


def port_answers(runner: Runner, port: int) -> bool:
    """Whether something listens on 127.0.0.1:`port`."""
    return runner.run(["bash", "-c", ': </dev/tcp/127.0.0.1/"$1"', "probe", str(port)]).ok


def token_argv(settings: AwsSsmEnv, caller_arn: str) -> list[str]:
    """The `aws eks get-token` argv the kubeconfig's exec user runs.

    A caller that already holds the role signs its own token. Any other caller,
    such as an SSO admin breaking glass, assumes the role for the token. An
    empty role means every caller signs its own.
    """
    argv = [
        "aws",
        "eks",
        "get-token",
        "--cluster-name",
        settings.cluster_name,
        "--region",
        settings.region,
        "--output",
        "json",
    ]
    if settings.role and not _holds_role(caller_arn, settings.role):
        argv += ["--role-arn", settings.role]
    return argv


def _holds_role(caller_arn: str, role_arn: str) -> bool:
    """Whether `caller_arn` is a session of `role_arn`: same account, same role name."""
    caller = caller_arn.split(":", 5)
    role = role_arn.split(":", 5)
    if len(caller) < 6 or len(role) < 6 or caller[4] != role[4]:
        return False
    return caller[5].startswith(f"assumed-role/{role[5].rsplit('/', 1)[-1]}/")


def kubeconfig_yaml(settings: AwsSsmEnv, ca_data: str, token: list[str], profile: str | None) -> str:
    """A kubeconfig for the tunnel's local port. Each string is JSON-quoted, which YAML reads as-is.

    The cluster, user and context share one name that includes the environment,
    so two environments' kubeconfigs merge without either replacing the other's.
    """
    name = f"{settings.cluster_name}-{settings.name}"
    q = json.dumps
    lines = [
        "apiVersion: v1",
        "kind: Config",
        "clusters:",
        f"  - name: {q(name)}",
        "    cluster:",
        f"      server: {q(f'https://127.0.0.1:{settings.local_port}')}",
        f"      certificate-authority-data: {q(ca_data)}",
        "users:",
        f"  - name: {q(name)}",
        "    user:",
        "      exec:",
        "        apiVersion: client.authentication.k8s.io/v1beta1",
        f"        command: {q(token[0])}",
        "        interactiveMode: Never",
        "        args:",
        *[f"          - {q(arg)}" for arg in token[1:]],
    ]
    if profile:
        lines += ["        env:", "          - name: AWS_PROFILE", f"            value: {q(profile)}"]
    lines += [
        "contexts:",
        f"  - name: {q(name)}",
        "    context:",
        f"      cluster: {q(name)}",
        f"      user: {q(name)}",
        f"current-context: {q(name)}",
        "",
    ]
    return "\n".join(lines)


def _online_node(runner: Runner, settings: AwsSsmEnv, profile: str | None) -> str:
    """The first running instance named `node_tag` that SSM reports Online."""
    found = runner.run(
        _aws(
            settings,
            profile,
            "ec2",
            "describe-instances",
            "--filters",
            f"Name=tag:Name,Values={settings.node_tag}",
            "Name=instance-state-name,Values=running",
            "--query",
            "Reservations[].Instances[].InstanceId",
            "--output",
            "json",
        )
    )
    if not found.ok:
        raise ConnectError(f"could not list the instances named `{settings.node_tag}`:\n{found.stderr.strip()}")
    instance_ids = _json_list(found.stdout)
    if instance_ids:
        online = runner.run(
            _aws(
                settings,
                profile,
                "ssm",
                "describe-instance-information",
                "--filters",
                f"Key=InstanceIds,Values={','.join(instance_ids)}",
                "Key=PingStatus,Values=Online",
                "--query",
                "InstanceInformationList[].InstanceId",
                "--output",
                "json",
            )
        )
        if not online.ok:
            raise ConnectError(f"could not ask SSM which nodes are online:\n{online.stderr.strip()}")
        online_ids = _json_list(online.stdout)
        if online_ids:
            return online_ids[0]
    raise ConnectError(f"no running instance named `{settings.node_tag}` is online in SSM")


def _json_list(stdout: str) -> list[str]:
    try:
        data = json.loads(stdout or "[]")
    except json.JSONDecodeError as e:
        raise ConnectError(f"could not parse the AWS CLI's output: {e}") from e
    return [x for x in data if isinstance(x, str)] if isinstance(data, list) else []


def _write_private(path: str, text: str) -> None:
    """Write a new file, mode 600, then move it over `path`, so a reader never sees half a file."""
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        _ = fh.write(text)
    os.replace(tmp, path)


def _record_path(workdir: str) -> str:
    return os.path.join(workdir, "session.pid")


def _owner_path(workdir: str) -> str:
    return os.path.join(workdir, "owner.pid")


def _read_pid(path: str) -> int | None:
    try:
        with open(path) as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 else None


def _forget(workdir: str) -> None:
    for path in (_record_path(workdir), _owner_path(workdir)):
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)


def find_tunnel(runner: Runner, settings: AwsSsmEnv, workdir: str) -> int | None:
    """The process group recorded in `workdir`, if its leader still runs this environment's session.

    A PID can be reused, so a live PID alone is not enough: `close` must
    never stop an unrelated process, nor another environment's tunnel. The
    leader must run `ssm start-session` to `settings.local_port`.
    """
    pid = _read_pid(_record_path(workdir))
    if pid is None or not _is_running(runner, pid):
        return None
    args = runner.run(["ps", "-o", "args=", "-p", str(pid)])
    ours = "start-session" in args.stdout and f"localPortNumber={settings.local_port}" in args.stdout
    return pid if args.ok and ours else None


def _is_running(runner: Runner, pid: int) -> bool:
    return runner.run(["kill", "-0", str(pid)]).ok


def stop_tunnel(runner: Runner, pid: int) -> None:
    """Stop the session's whole process group.

    The port-forward runs in session-manager-plugin, a child that ignores a
    signal to the aws process alone.
    """
    _ = runner.run(["kill", "--", f"-{pid}"])


def close_tunnel(runner: Runner, settings: AwsSsmEnv, workdir: str) -> int | None:
    """Stop the tunnel recorded in `workdir` and drop the record. Returns the stopped group, if one ran."""
    pid = find_tunnel(runner, settings, workdir)
    if pid is not None:
        stop_tunnel(runner, pid)
    _forget(workdir)
    return pid


def owner_watch_argv(owner_pid: int, session: int, interval: float = OWNER_POLL_SECONDS) -> list[str]:
    """The command that waits for `owner_pid` to exit, then stops the process group `session`."""
    return ["bash", "-c", _OWNER_WATCH, "tangier-connect-owner", str(owner_pid), str(session), str(interval)]


def _check_owner(runner: Runner, owner_pid: int) -> None:
    # `kill -0 0` signals the caller's own group and succeeds, so check the range too.
    if owner_pid < 1:
        raise ConnectError(f"--owner-pid {owner_pid} is not a process ID")
    if not _is_running(runner, owner_pid):
        raise ConnectError(f"--owner-pid {owner_pid} names no running process that you can signal")


def open_tunnel(
    runner: Runner,
    settings: AwsSsmEnv,
    workdir: str,
    *,
    profile: str | None = None,
    owner_pid: int | None = None,
) -> tuple[str, int]:
    """Open the SSM port-forward for `settings` and write its kubeconfig in `workdir`.

    Returns the kubeconfig's path and the session's process group. The session
    leads its own process group, so it outlives this call: in CI the runner reaps
    it at job end. Every failure raises before the session starts, or stops it.

    Each `aws` call runs under `profile`, and the kubeconfig pins it. When the
    credentials check fails under a profile, this raises `NeedsLogin`.

    A live tunnel recorded in `workdir` whose port answers is reused: this
    returns its kubeconfig and group and starts nothing. The credentials and
    token checks still run first, so an expired login still raises.

    With `owner_pid`, a new tunnel stops soon after that process exits, even
    while this call still waits for the port. A reused tunnel keeps the owner it
    was opened with, or none. A tunnel whose owner has exited is replaced, not
    reused, because its watcher is about to stop it.
    """
    if owner_pid is not None:
        _check_owner(runner, owner_pid)

    for program in ("aws", "session-manager-plugin"):
        if runner.which(program) is None:
            raise ConnectError(
                f"{program} not found on PATH — the tunnel needs the AWS CLI v2 and its Session Manager plugin"
            )

    caller = runner.run(
        ["aws", "sts", "get-caller-identity", "--query", "Arn", "--output", "text", *_profile_args(profile)]
    )
    if not caller.ok:
        if profile:
            raise NeedsLogin(
                f"the AWS credentials for profile `{profile}` do not work — run `aws sso login --profile {profile}`:\n"
                f"{caller.stderr.strip()}",
                profile,
            )
        raise ConnectError(
            "the AWS credentials do not work — to use an SSO profile, set `[aws-ssm] profile` or `AWS_PROFILE`:\n"
            f"{caller.stderr.strip()}"
        )
    caller_arn = caller.stdout.strip()
    token = token_argv(settings, caller_arn)
    _log(f"caller {caller_arn}; token: {' '.join(token)}")

    # kubectl reports only the exec command's exit code, so check it once here,
    # where its stderr can be shown. The token itself goes nowhere.
    # The kubeconfig pins the profile in its exec `env`, so the stored argv has no `--profile`.
    checked = runner.run([*token, *_profile_args(profile)])
    if not checked.ok:
        raise ConnectError(f"the token command failed:\n{checked.stderr.strip()}")

    kubeconfig = os.path.join(workdir, "kubeconfig")
    recorded = find_tunnel(runner, settings, workdir)
    if recorded is not None:
        owner = _read_pid(_owner_path(workdir))
        if owner is not None and not _is_running(runner, owner):
            _log(f"the owner of the tunnel in process group {recorded}, process {owner}, has exited; replacing it")
        elif port_answers(runner, settings.local_port) and os.path.exists(kubeconfig):
            until = f"when process {owner} exits" if owner is not None else "only when it is closed"
            _log(f"reusing the tunnel on 127.0.0.1:{settings.local_port}; it stops {until}")
            return kubeconfig, recorded
        else:
            _log(f"the tunnel in process group {recorded} does not answer; replacing it")
        stop_tunnel(runner, recorded)
    _forget(workdir)

    target = _online_node(runner, settings, profile)

    if port_answers(runner, settings.local_port):
        raise ConnectError(
            f"127.0.0.1:{settings.local_port} is in use — stop the other tunnel, "
            f"or set `[aws-ssm.{settings.name}] local_port`"
        )

    ca = runner.run(
        _aws(
            settings,
            profile,
            "ssm",
            "get-parameter",
            "--name",
            settings.ca_parameter,
            "--query",
            "Parameter.Value",
            "--output",
            "text",
        )
    )
    if not ca.ok:
        raise ConnectError(f"could not read the cluster CA from `{settings.ca_parameter}`:\n{ca.stderr.strip()}")
    ca_data = base64.b64encode(ca.stdout.strip().encode() + b"\n").decode()

    os.makedirs(workdir, exist_ok=True)
    session_log = os.path.join(workdir, "session.log")
    _write_private(kubeconfig, kubeconfig_yaml(settings, ca_data, token, profile))
    # The runner appends to the log; a failure should show this session's output alone.
    with open(session_log, "w"):
        pass

    pid = runner.spawn(
        _aws(
            settings,
            profile,
            "ssm",
            "start-session",
            "--target",
            target,
            "--document-name",
            "AWS-StartPortForwardingSession",
            "--parameters",
            f"portNumber={settings.remote_port},localPortNumber={settings.local_port}",
        ),
        log=session_log,
    )
    try:
        if owner_pid is not None:
            _ = runner.spawn(owner_watch_argv(owner_pid, pid), log=session_log)
            _write_private(_owner_path(workdir), f"{owner_pid}\n")
        _write_private(_record_path(workdir), f"{pid}\n")
        for _ in range(OPEN_POLLS):
            if port_answers(runner, settings.local_port):
                owned = f"; it stops when process {owner_pid} exits" if owner_pid is not None else ""
                _log(f"{target}:{settings.remote_port} on 127.0.0.1:{settings.local_port}{owned}")
                return kubeconfig, pid
            if not _is_running(runner, pid):
                break
            runner.sleep(1)
        raise ConnectError(f"the port-forward did not open. Session log:\n{_read(session_log)}")
    except BaseException:
        # Ctrl-C included: the session is in its own session, so nothing else stops it.
        stop_tunnel(runner, pid)
        _forget(workdir)
        raise


def _read(path: str) -> str:
    try:
        with open(path) as fh:
            return fh.read().strip() or "(empty)"
    except OSError:
        return "(none)"
