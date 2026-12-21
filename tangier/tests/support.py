"""Shared test helpers.

`make_config` builds TOML and runs it through the real parser rather than
constructing a `Config` by hand. A hand-built helper is a parallel
reimplementation of the parser that drifts from it — and a drifted helper
proves nothing about the code that actually runs.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
from typing import Any

from tangier import cli
from tangier.config import Config, read_config
from tangier.runner import Result, Runner

# The checkout's root, for tests that read its files or run its `bin/` scripts.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# regctl's real stderr for a missing tag and for a private repo with no login, ref shortened.
NOT_FOUND = Result(
    1,
    "",
    "failed to get manifest r/svc:t: request failed: not found [http 404]: "
    '{"errors":[{"code":"MANIFEST_UNKNOWN","message":"manifest unknown"}]}',
)
UNAUTHORIZED = Result(1, "", "failed to get manifest r/svc:t: unauthorized")


class Raw(str):
    """A TOML fragment to emit verbatim, for syntax the renderer can't express.

    Use it for inline tables: `Raw('{ cmd = "bin/test" }')`.
    """


def _toml_value(val: Any) -> str:
    if isinstance(val, Raw):
        return str(val)
    if val is True:
        return "true"
    if val is False:
        return "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        return f'"{val}"'
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(v) for v in val) + "]"
    if isinstance(val, dict):
        return "{ " + ", ".join(f'"{k}" = {_toml_value(v)}' for k, v in val.items()) + " }"
    raise TypeError(f"unsupported TOML value: {val!r}")


def to_toml(tables: dict[str, dict[str, Any]]) -> str:
    """Render {table: {key: value}} as TOML text."""
    out: list[str] = []
    for name, body in tables.items():
        out.append(f"[{name}]")
        for key, val in body.items():
            out.append(f"{key} = {_toml_value(val)}")
        out.append("")
    return "\n".join(out)


def parse_toml(body: str) -> Config:
    """Parse TOML text through the real reader, swallowing parse warnings."""
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
        _ = fh.write(body)
        path = fh.name
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            return read_config(path)
    finally:
        os.unlink(path)


def parse_toml_stderr(body: str) -> str:
    """Parse TOML text and return whatever warnings went to stderr."""
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
        _ = fh.write(body)
        path = fh.name
    try:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            _ = read_config(path)
        return stderr.getvalue()
    finally:
        os.unlink(path)


def make_config(**tables: dict[str, Any]) -> Config:
    """Build a Config from table definitions, via TOML and the real parser.

    Keyword names are table names; use `**{"unittest-files": {...}}` for names
    that aren't valid Python identifiers.
    """
    return parse_toml(to_toml(tables))


def write_config(testcase: Any, body: str) -> str:
    """Write `body` to a temporary `.toml` file, removed when `testcase` ends, and return its path.

    For tests that drive `cli.main(["--config", path, ...])`. Build `body` with
    `to_toml` when it fits.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
        _ = fh.write(body)
    testcase.addCleanup(os.unlink, fh.name)
    return fh.name


def run_cli(*argv: str, runner: Runner | None = None, cwd: str | None = None) -> tuple[int, str, str]:
    """Run `tangier <argv>` in-process, in `cwd` when given. Returns (exit code, stdout, stderr).

    An argparse exit counts as the exit code, so a usage error reads like any other.
    """
    out, err = io.StringIO(), io.StringIO()
    where = contextlib.chdir(cwd) if cwd else contextlib.nullcontext()
    with where, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(argv), runner=runner)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def make_git_repo(testcase: Any, files: dict[str, str]) -> str:
    """Create a throwaway git repo containing `files`, returning its path."""
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    root = tmp.name
    for rel, content in files.items():
        full = os.path.join(root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            _ = fh.write(content)
    for cmd in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"],
    ):
        _ = subprocess.run(["git", "-C", root, *cmd], capture_output=True, check=True)
    return root


def make_origin(testcase: Any, repo: str) -> str:
    """Give `repo` a bare `origin` holding its HEAD as `main`, returning the origin's path.

    The path is a valid clone URL, so a test can make a second clone of it and
    observe what the first one pushed.
    """
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    origin = tmp.name
    for cmd in (
        ["init", "-q", "--bare", "--initial-branch=main", origin],
        ["-C", repo, "remote", "add", "origin", origin],
        ["-C", repo, "push", "-q", "origin", "HEAD:refs/heads/main"],
    ):
        _ = subprocess.run(["git", *cmd], capture_output=True, check=True)
    return origin


def make_workload(kind: str, pod: dict, name: str = "w", **meta: Any) -> dict:
    """A k8s `kind` object holding `pod` as its pod spec, wherever that kind keeps it."""
    if kind == "Pod":
        spec = pod
    elif kind == "CronJob":
        spec = {"jobTemplate": {"spec": {"template": {"spec": pod}}}}
    else:
        spec = {"template": {"spec": pod}}
    return {"kind": kind, "metadata": {"name": name, **meta}, "spec": spec}


def make_configmap(name: str, **meta: Any) -> dict:
    return {"kind": "ConfigMap", "metadata": {"name": name, **meta}}


def env_from(*refs: tuple[str, str]) -> dict:
    """A pod spec with one container reading each `(kind, name)` through `envFrom`."""
    key = {"ConfigMap": "configMapRef", "Secret": "secretRef"}
    return {"containers": [{"name": "c", "envFrom": [{key[k]: {"name": n}} for k, n in refs]}]}


class RecordingRunner:
    """A Runner that records calls and replays canned responses.

    `responses` maps an argv **prefix tuple** to either a Result or a list of
    Results consumed in order — so `rollout status` can fail twice then succeed.
    Longest matching prefix wins, so a specific rule beats a general one.

    `slept` accumulates the values passed to `sleep`, which is how the poll
    loop's clock is faked: a 600s timeout costs microseconds and no test needs
    to import `time`.
    """

    def __init__(self, responses: dict[tuple[str, ...], Any] | None = None, *, spawn_pid: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.spawn_pid = spawn_pid
        self.pipes: list[list[list[str]]] = []
        self.stdins: list[str | None] = []
        self.envs: list[dict[str, str] | None] = []
        # One per `pipe` call: the env its stages ran with.
        self.pipe_envs: list[dict[str, str] | None] = []
        self.slept: list[float] = []
        self.spawned: list[list[str]] = []
        self.responses = dict(responses or {})
        self.missing: set[str] = set()

    def _lookup(self, argv: list[str]) -> Result:
        best: tuple[int, Any] | None = None
        for prefix, response in self.responses.items():
            if tuple(argv[: len(prefix)]) == prefix and (best is None or len(prefix) > best[0]):
                best = (len(prefix), response)
        if best is None:
            return Result(0)
        response = best[1]
        if isinstance(response, list):
            if not response:
                return Result(0)
            # A queued sequence: consume one entry per call, then hold the last.
            return response.pop(0) if len(response) > 1 else response[0]
        return response

    def run(
        self,
        argv: list[str],
        *,
        input: str | None = None,
        capture: bool = True,
        env: dict[str, str] | None = None,
        check: bool = False,
        pass_fds: tuple[int, ...] = (),
    ) -> Result:
        self.calls.append(list(argv))
        self.stdins.append(input)
        self.envs.append(env)
        return self._lookup(argv)

    def pipe(self, stages: list[list[str]], *, input: str | None = None, env: dict[str, str] | None = None) -> Result:
        self.pipes.append([list(s) for s in stages])
        self.pipe_envs.append(env)
        for stage in stages:
            self.calls.append(list(stage))
        self.stdins.append(input)
        return self._lookup(stages[-1] if stages else [])

    def spawn(
        self, argv: list[str], *, log: str, env: dict[str, str] | None = None, pass_fds: tuple[int, ...] = ()
    ) -> int:
        """Record the call and start nothing. Nothing holds the job's `alive` lock, so the job reads as died."""
        self.spawned.append(list(argv))
        return self.spawn_pid

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)

    def which(self, program: str) -> str | None:
        return None if program in self.missing else f"/usr/bin/{program}"

    def commands(self, *, binary: str | None = None) -> list[str]:
        """Recorded calls as joined strings, optionally filtered by binary."""
        return [" ".join(c) for c in self.calls if binary is None or (c and c[0] == binary)]
