"""`tangier connect show`, `open` and `close`, through the CLI with a fake runner.

The fake answers every `aws` call and the port probe, so each failure path runs
without AWS. Errors are asserted on the fragment a person acts on.
"""

import contextlib
import json
import os
import select
import signal
import stat
import tempfile
import unittest
import warnings
from unittest import mock

from tangier.connect import OPEN_POLLS, owner_watch_argv
from tangier.runner import Result, Subprocess
from tangier.tests.support import RecordingRunner, run_cli, write_config

ROLE = "arn:aws:iam::1:role/ci/deploy-uat"
CONFIG = f"""
[deploy]
connect = "aws-ssm"

[deploy.uat]
namespace = "u"
overlay = "o"

[deploy.legacy]
namespace = "l"
overlay = "o"
connect = "tailnet"

[aws-ssm]
region = "ap-southeast-6"
node_tag = "k3s-*"
ca_parameter = "/k3s/ca"
cluster_name = "astro"

[aws-ssm.uat]
role = "{ROLE}"
local_port = 7443

[aws-ssm.cluster]
role = "arn:aws:iam::1:role/ci/deploy-cluster"
local_port = 7443
"""
# The same, with a shared profile.
PROFILE_CONFIG = CONFIG.replace('cluster_name = "astro"\n', 'cluster_name = "astro"\nprofile = "astro-sso"\n')

PROBE = ("bash", "-c", ': </dev/tcp/127.0.0.1/"$1"', "probe", "7443")
SESSION_ARGS = (
    "aws ssm start-session --target i-b --document-name AWS-StartPortForwardingSession "
    "--parameters portNumber=6443,localPortNumber=7443 --region ap-southeast-6\n"
)


def healthy(
    overrides: dict | None = None, caller: str = "arn:aws:sts::1:assumed-role/AdminAccess/sam"
) -> RecordingRunner:
    responses = {
        ("aws", "sts", "get-caller-identity"): Result(0, stdout=caller + "\n"),
        ("aws", "eks", "get-token"): Result(0, stdout="{}"),
        ("aws", "ec2", "describe-instances"): Result(0, stdout=json.dumps(["i-a", "i-b"])),
        ("aws", "ssm", "describe-instance-information"): Result(0, stdout=json.dumps(["i-b"])),
        ("aws", "ssm", "get-parameter"): Result(0, stdout="-----BEGIN CERTIFICATE-----\n"),
        # Closed before the session starts, then open on the second poll.
        PROBE: [Result(1), Result(1), Result(0)],
    }
    responses.update(overrides or {})
    return RecordingRunner(responses, spawn_pid=4242)


def kubeconfig(role_arn: bool = True, profile: str | None = None) -> str:
    """The kubeconfig `healthy()` leads to. The CA is base64 of the PEM line plus a newline."""
    role = ['          - "--role-arn"', f'          - "{ROLE}"'] if role_arn else []
    env = ["        env:", "          - name: AWS_PROFILE", f'            value: "{profile}"'] if profile else []
    return "\n".join(
        [
            "apiVersion: v1",
            "kind: Config",
            "clusters:",
            '  - name: "astro-uat"',
            "    cluster:",
            '      server: "https://127.0.0.1:7443"',
            '      certificate-authority-data: "LS0tLS1CRUdJTiBDRVJUSUZJQ0FURS0tLS0tCg=="',
            "users:",
            '  - name: "astro-uat"',
            "    user:",
            "      exec:",
            "        apiVersion: client.authentication.k8s.io/v1beta1",
            '        command: "aws"',
            "        interactiveMode: Never",
            "        args:",
            '          - "eks"',
            '          - "get-token"',
            '          - "--cluster-name"',
            '          - "astro"',
            '          - "--region"',
            '          - "ap-southeast-6"',
            '          - "--output"',
            '          - "json"',
            *role,
            *env,
            "contexts:",
            '  - name: "astro-uat"',
            "    context:",
            '      cluster: "astro-uat"',
            '      user: "astro-uat"',
            'current-context: "astro-uat"',
            "",
        ]
    )


class ConnectCase(unittest.TestCase):
    def setUp(self) -> None:
        self.config = write_config(self, CONFIG)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        _ = os.environ.pop("AWS_PROFILE", None)
        _ = os.environ.pop("AWS_ACCESS_KEY_ID", None)
        _ = os.environ.pop("RUNNER_TEMP", None)

    def use_profile_config(self) -> None:
        self.config = write_config(self, PROFILE_CONFIG)

    def run_cli(self, *argv: str, runner: RecordingRunner | None = None) -> tuple[int, str, str]:
        return run_cli("--config", self.config, "connect", *argv, runner=runner or RecordingRunner())

    def open(self, runner: RecordingRunner, *flags: str) -> tuple[int, str, str]:
        return self.run_cli("open", "uat", "--dir", self.dir, *flags, runner=runner)

    def written(self) -> str:
        with open(os.path.join(self.dir, "kubeconfig")) as fh:
            return fh.read()

    def record(self, pid: int = 999, kubeconfig: str | None = "an earlier kubeconfig") -> None:
        """A tunnel an earlier `open` recorded in the directory."""
        with open(os.path.join(self.dir, "session.pid"), "w") as fh:
            _ = fh.write(f"{pid}\n")
        if kubeconfig is not None:
            with open(os.path.join(self.dir, "kubeconfig"), "w") as fh:
                _ = fh.write(kubeconfig)

    def recorded(self) -> str | None:
        try:
            with open(os.path.join(self.dir, "session.pid")) as fh:
                return fh.read().strip()
        except FileNotFoundError:
            return None


class TestShow(ConnectCase):
    def test_aws_ssm_prints_the_method_role_and_region(self) -> None:
        code, out, _ = self.run_cli("show", "uat")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["connect=aws-ssm", f"aws-role={ROLE}", "aws-region=ap-southeast-6"])

    def test_a_config_profile_prints_aws_profile(self) -> None:
        self.use_profile_config()
        code, out, _ = self.run_cli("show", "uat")
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(),
            ["connect=aws-ssm", f"aws-role={ROLE}", "aws-region=ap-southeast-6", "aws-profile=astro-sso"],
        )

    def test_aws_profile_wins_over_the_config_profile(self) -> None:
        self.use_profile_config()
        os.environ["AWS_PROFILE"] = "mine"
        code, out, _ = self.run_cli("show", "uat")
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(), ["connect=aws-ssm", f"aws-role={ROLE}", "aws-region=ap-southeast-6", "aws-profile=mine"]
        )

    def test_access_keys_in_the_environment_print_no_profile(self) -> None:
        # CI: the OIDC step's keys must not be overridden by a shared profile.
        self.use_profile_config()
        os.environ["AWS_ACCESS_KEY_ID"] = "AKIA..."
        _, out, _ = self.run_cli("show", "uat")
        self.assertEqual(out.splitlines(), ["connect=aws-ssm", f"aws-role={ROLE}", "aws-region=ap-southeast-6"])

    def test_a_connection_only_environment_prints_its_aws_ssm_keys(self) -> None:
        code, out, _ = self.run_cli("show", "cluster")
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(),
            ["connect=aws-ssm", "aws-role=arn:aws:iam::1:role/ci/deploy-cluster", "aws-region=ap-southeast-6"],
        )

    def test_another_method_prints_only_the_method(self) -> None:
        _, out, _ = self.run_cli("show", "legacy")
        self.assertEqual(out.splitlines(), ["connect=tailnet"])

    def test_an_unknown_environment_lists_the_known_ones(self) -> None:
        code, _, err = self.run_cli("show", "staging")
        self.assertEqual(code, 2)
        self.assertIn("known: legacy, uat; connection-only: cluster", err)


class TestOpen(ConnectCase):
    def test_opens_the_port_forward_to_an_online_node_and_prints_the_kubeconfig(self) -> None:
        runner = healthy()
        code, out, _ = self.open(runner)
        self.assertEqual(code, 0)
        kubeconfig = os.path.join(self.dir, "kubeconfig")
        self.assertEqual(out.strip(), kubeconfig)
        self.assertEqual(
            runner.spawned,
            [
                [
                    "aws",
                    "ssm",
                    "start-session",
                    "--target",
                    "i-b",
                    "--document-name",
                    "AWS-StartPortForwardingSession",
                    "--parameters",
                    "portNumber=6443,localPortNumber=7443",
                    "--region",
                    "ap-southeast-6",
                ]
            ],
        )
        aws = runner.commands(binary="aws")
        self.assertTrue(any("describe-instances" in c and "Name=tag:Name,Values=k3s-*" in c for c in aws), aws)
        self.assertTrue(any("get-parameter" in c and "--name /k3s/ca" in c for c in aws), aws)

    def test_the_kubeconfig_is_private_and_signs_through_the_role(self) -> None:
        _ = self.open(healthy())
        path = os.path.join(self.dir, "kubeconfig")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(self.written(), kubeconfig())

    def test_a_caller_that_already_holds_the_role_signs_its_own_token(self) -> None:
        _ = self.open(healthy(caller="arn:aws:sts::1:assumed-role/deploy-uat/GitHubActions"))
        self.assertEqual(self.written(), kubeconfig(role_arn=False))

    def test_a_role_of_the_same_name_in_another_account_still_assumes_the_role(self) -> None:
        _ = self.open(healthy(caller="arn:aws:sts::2:assumed-role/deploy-uat/GitHubActions"))
        self.assertEqual(self.written(), kubeconfig())

    def test_an_empty_role_overrides_a_shared_one_and_the_caller_signs_its_own_token(self) -> None:
        shared = CONFIG.replace("[aws-ssm]\n", f'[aws-ssm]\nrole = "{ROLE}"\n')
        self.config = write_config(self, shared.replace(f'[aws-ssm.uat]\nrole = "{ROLE}"', '[aws-ssm.uat]\nrole = ""'))
        runner = healthy()
        code, _, _ = self.open(runner)
        self.assertEqual(code, 0)
        self.assertEqual(self.written(), kubeconfig(role_arn=False))
        self.assertFalse([c for c in runner.commands(binary="aws") if "--role-arn" in c])

    def test_a_profile_is_pinned_in_the_kubeconfig(self) -> None:
        os.environ["AWS_PROFILE"] = "astro-admin"
        _ = self.open(healthy())
        self.assertEqual(self.written(), kubeconfig(profile="astro-admin"))

    def test_the_config_profile_is_pinned_and_passed_to_each_aws_call(self) -> None:
        self.use_profile_config()
        runner = healthy()
        code, _, _ = self.open(runner)
        self.assertEqual(code, 0)
        self.assertEqual(self.written(), kubeconfig(profile="astro-sso"))
        aws = [*runner.commands(binary="aws"), *(" ".join(c) for c in runner.spawned)]
        self.assertTrue(aws)
        for call in aws:
            self.assertTrue(call.endswith("--profile astro-sso"), call)

    def test_failing_credentials_under_a_profile_need_a_login(self) -> None:
        self.use_profile_config()
        runner = healthy({("aws", "sts", "get-caller-identity"): Result(255, stderr="Token has expired")})
        code, out, err = self.open(runner)
        self.assertEqual(code, 3)
        self.assertEqual(out, "")
        self.assertIn("aws sso login --profile astro-sso", err)
        self.assertIn("Token has expired", err)
        self.assertEqual(err.splitlines()[-1], "tangier connect: needs-login profile=astro-sso")
        self.assertEqual(runner.spawned, [])

    def test_failing_credentials_with_no_profile_exit_2(self) -> None:
        runner = healthy({("aws", "sts", "get-caller-identity"): Result(255, stderr="Unable to locate credentials")})
        code, _, err = self.open(runner)
        self.assertEqual(code, 2)
        self.assertIn("`[aws-ssm] profile`", err)
        self.assertNotIn("needs-login", err)

    def test_the_session_is_recorded_privately(self) -> None:
        _ = self.open(healthy())
        self.assertEqual(self.recorded(), "4242")
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, "session.pid")).st_mode), 0o600)

    def test_a_live_recorded_tunnel_is_reused(self) -> None:
        self.record()
        runner = healthy({("ps", "-o", "args=", "-p", "999"): Result(0, stdout=SESSION_ARGS), PROBE: Result(0)})
        code, out, _ = self.open(runner)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), os.path.join(self.dir, "kubeconfig"))
        self.assertEqual(self.written(), "an earlier kubeconfig")
        self.assertEqual(runner.spawned, [])
        self.assertNotIn(["kill", "--", "-999"], runner.calls)

    def test_reuse_still_checks_the_login_first(self) -> None:
        self.use_profile_config()
        self.record()
        runner = healthy(
            {
                ("aws", "sts", "get-caller-identity"): Result(255, stderr="Token has expired"),
                ("ps", "-o", "args=", "-p", "999"): Result(0, stdout=SESSION_ARGS),
                PROBE: Result(0),
            }
        )
        code, _, _ = self.open(runner)
        self.assertEqual(code, 3)
        # The tunnel survives, so the retry after the login reuses it.
        self.assertEqual(runner.spawned, [])
        self.assertNotIn(["kill", "--", "-999"], runner.calls)
        self.assertEqual(self.recorded(), "999")

    def test_a_live_tunnel_whose_kubeconfig_is_gone_is_stopped_and_replaced(self) -> None:
        self.record(kubeconfig=None)
        # Open for the reuse check, closed once the old tunnel stops, then open for the new one.
        runner = healthy(
            {
                ("ps", "-o", "args=", "-p", "999"): Result(0, stdout=SESSION_ARGS),
                PROBE: [Result(0), Result(1), Result(1), Result(0)],
            }
        )
        code, _, _ = self.open(runner)
        self.assertEqual(code, 0)
        self.assertIn(["kill", "--", "-999"], runner.calls)
        self.assertEqual(len(runner.spawned), 1)
        self.assertEqual(self.written(), kubeconfig())

    def test_in_ci_each_open_gets_a_new_directory_under_runner_temp(self) -> None:
        runner_temp = tempfile.mkdtemp(dir=self.dir)
        os.environ["RUNNER_TEMP"] = runner_temp
        code, out, err = self.run_cli("open", "uat", runner=healthy())
        self.assertEqual(code, 0)
        self.assertTrue(out.strip().startswith(runner_temp + os.sep), out)
        self.assertIn("`kill -- -4242`", err)

    def test_a_record_of_an_unrelated_process_is_replaced_and_left_alone(self) -> None:
        self.record()
        runner = healthy({("ps", "-o", "args=", "-p", "999"): Result(0, stdout="python3 -m http.server\n")})
        code, _, _ = self.open(runner)
        self.assertEqual(code, 0)
        self.assertEqual(len(runner.spawned), 1)
        self.assertNotIn(["kill", "--", "-999"], runner.calls)
        self.assertEqual(self.recorded(), "4242")
        self.assertEqual(self.written(), kubeconfig())

    def test_a_live_tunnel_whose_port_does_not_answer_is_stopped_and_replaced(self) -> None:
        self.record()
        runner = healthy({("ps", "-o", "args=", "-p", "999"): Result(0, stdout=SESSION_ARGS)})
        code, _, _ = self.open(runner)
        self.assertEqual(code, 0)
        self.assertIn(["kill", "--", "-999"], runner.calls)
        self.assertEqual(len(runner.spawned), 1)
        self.assertEqual(self.recorded(), "4242")

    def test_a_failed_open_drops_the_record(self) -> None:
        runner = healthy({PROBE: Result(1)})
        _ = self.open(runner)
        self.assertIsNone(self.recorded())

    def test_a_connection_only_environment_opens(self) -> None:
        runner = healthy()
        code, out, _ = self.run_cli("open", "cluster", "--dir", self.dir, runner=runner)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), os.path.join(self.dir, "kubeconfig"))
        self.assertEqual(len(runner.spawned), 1)
        self.assertIn('"arn:aws:iam::1:role/ci/deploy-cluster"', self.written())
        self.assertIn('current-context: "astro-cluster"', self.written())

    def test_no_online_node_names_the_node_tag(self) -> None:
        runner = healthy({("aws", "ssm", "describe-instance-information"): Result(0, stdout="[]")})
        code, _, err = self.open(runner)
        self.assertEqual(code, 2)
        self.assertIn("`k3s-*`", err)
        self.assertEqual(runner.spawned, [])

    def test_a_port_in_use_fails_before_the_session_starts(self) -> None:
        runner = healthy({PROBE: Result(0)})
        code, _, err = self.open(runner)
        self.assertEqual(code, 2)
        self.assertIn("127.0.0.1:7443 is in use", err)
        self.assertEqual(runner.spawned, [])

    def test_a_failing_token_command_prints_its_stderr(self) -> None:
        runner = healthy({("aws", "eks", "get-token"): Result(255, stderr="AccessDenied: not authorized")})
        code, _, err = self.open(runner)
        self.assertEqual(code, 2)
        self.assertIn("AccessDenied: not authorized", err)
        self.assertEqual(runner.spawned, [])

    def test_a_session_that_dies_prints_its_log_and_stops_the_group(self) -> None:
        with open(os.path.join(self.dir, "session.log"), "w") as fh:
            _ = fh.write("an earlier run's log\n")
        runner = healthy({PROBE: Result(1), ("kill", "-0"): [Result(0), Result(1)]})
        original_spawn = runner.spawn

        def spawn(argv, *, log, env=None, pass_fds=()):
            with open(log, "a") as fh:
                _ = fh.write("TargetNotConnected\n")
            return original_spawn(argv, log=log, env=env, pass_fds=pass_fds)

        runner.spawn = spawn
        code, out, err = self.open(runner)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("TargetNotConnected", err)
        self.assertNotIn("an earlier run's log", err)
        self.assertIn(["kill", "--", "-4242"], runner.calls)

    def test_a_port_that_never_opens_times_out_and_stops_the_group(self) -> None:
        runner = healthy({PROBE: Result(1)})
        code, out, err = self.open(runner)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("did not open", err)
        self.assertEqual(len(runner.slept), OPEN_POLLS)
        self.assertIn(["kill", "--", "-4242"], runner.calls)

    def test_an_interrupt_while_waiting_stops_the_group(self) -> None:
        runner = healthy({PROBE: Result(1)})

        def interrupted(seconds: float) -> None:
            raise KeyboardInterrupt

        runner.sleep = interrupted
        with self.assertRaises(KeyboardInterrupt):
            _ = self.open(runner)
        self.assertIn(["kill", "--", "-4242"], runner.calls)

    def test_an_owner_gets_a_watcher_for_the_session_group(self) -> None:
        runner = healthy()
        code, _, err = self.open(runner, "--owner-pid", "777")
        self.assertEqual(code, 0)
        session, watcher = runner.spawned
        self.assertIn("start-session", session)
        self.assertEqual(watcher, owner_watch_argv(777, 4242))
        self.assertIn("stops when process 777 exits", err)
        self.assertEqual(self.recorded(), "4242")

    def test_the_watcher_runs_while_the_port_is_still_closed(self) -> None:
        runner = healthy({PROBE: Result(1)})
        code, _, _ = self.open(runner, "--owner-pid", "777")
        self.assertEqual(code, 2)
        self.assertIn(owner_watch_argv(777, 4242), runner.spawned)

    def test_a_bad_or_dead_owner_starts_nothing(self) -> None:
        for pid in ("0", "-1", "777"):
            with self.subTest(pid=pid):
                runner = healthy({("kill", "-0", "777"): Result(1)})
                code, out, err = self.open(runner, "--owner-pid", pid)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("--owner-pid", err)
                self.assertEqual(runner.commands(binary="aws"), [])
                self.assertEqual(runner.spawned, [])

    def test_a_reused_tunnel_keeps_its_owner_and_says_so(self) -> None:
        self.assertEqual(self.open(healthy(), "--owner-pid", "555")[0], 0)
        runner = healthy({("ps", "-o", "args=", "-p", "4242"): Result(0, stdout=SESSION_ARGS), PROBE: Result(0)})
        code, _, err = self.open(runner, "--owner-pid", "777")
        self.assertEqual(code, 0)
        self.assertEqual(runner.spawned, [])
        self.assertIn("it stops when process 555 exits", err)

    def test_a_reused_tunnel_without_an_owner_gains_none(self) -> None:
        self.assertEqual(self.open(healthy())[0], 0)
        runner = healthy({("ps", "-o", "args=", "-p", "4242"): Result(0, stdout=SESSION_ARGS), PROBE: Result(0)})
        code, _, err = self.open(runner, "--owner-pid", "777")
        self.assertEqual(code, 0)
        self.assertEqual(runner.spawned, [])
        self.assertIn("it stops only when it is closed", err)

    def test_a_tunnel_whose_owner_exited_is_replaced(self) -> None:
        # The port still answers: the old owner's watcher has not polled yet.
        self.assertEqual(self.open(healthy(), "--owner-pid", "555")[0], 0)
        runner = healthy(
            {
                ("ps", "-o", "args=", "-p", "4242"): Result(0, stdout=SESSION_ARGS),
                ("kill", "-0", "555"): Result(1),
            }
        )
        code, _, err = self.open(runner, "--owner-pid", "777")
        self.assertEqual(code, 0)
        self.assertIn("process 555, has exited; replacing it", err)
        self.assertIn(["kill", "--", "-4242"], runner.calls)
        self.assertEqual(runner.spawned[1], owner_watch_argv(777, 4242))

    def test_an_environment_of_another_method_names_it(self) -> None:
        runner = RecordingRunner()
        code, _, err = self.run_cli("open", "legacy", runner=runner)
        self.assertEqual(code, 2)
        self.assertIn("connects by tailnet", err)
        self.assertEqual(runner.calls, [])


class TestOwnerWatch(unittest.TestCase):
    """The watcher command itself, against real processes. A fake runner cannot prove it."""

    def spawn(self, argv: list[str], *, pass_fds: tuple[int, ...] = ()) -> int:
        with warnings.catch_warnings():
            # `spawn` drops its Popen while the process runs, by design.
            warnings.simplefilter("ignore", ResourceWarning)
            pid = Subprocess().spawn(argv, log=os.devnull, pass_fds=pass_fds)

        def stop() -> None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
            with contextlib.suppress(ChildProcessError):
                _ = os.waitpid(pid, 0)

        self.addCleanup(stop)
        return pid

    def test_the_whole_session_group_ends_after_the_owner_does(self) -> None:
        # Each process in the session holds the pipe's write end, so the read end
        # reaches end-of-file only once the last of them is gone.
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        owner = self.spawn(["sleep", "60"])
        session = self.spawn(["bash", "-c", "sleep 60 & wait"], pass_fds=(write_end,))
        os.close(write_end)
        watcher = self.spawn(owner_watch_argv(owner, session, 0.05))

        ended, _, _ = select.select([read_end], [], [], 0.3)
        self.assertEqual(ended, [], "the session ended while its owner still ran")

        os.kill(owner, signal.SIGKILL)
        # `kill -0` succeeds on a zombie, so reap the owner.
        _ = os.waitpid(owner, 0)
        ended, _, _ = select.select([read_end], [], [], 10)
        self.assertEqual(ended, [read_end], "the session outlived its owner")
        self.assertEqual(os.read(read_end, 1), b"")
        _, status = os.waitpid(watcher, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)

    def test_the_watcher_ends_with_the_session_and_leaves_the_owner(self) -> None:
        owner = self.spawn(["sleep", "60"])
        session = self.spawn(["sleep", "60"])
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        watcher = self.spawn(owner_watch_argv(owner, session, 0.05), pass_fds=(write_end,))
        os.close(write_end)

        os.kill(session, signal.SIGKILL)
        _ = os.waitpid(session, 0)
        ended, _, _ = select.select([read_end], [], [], 10)
        self.assertEqual(ended, [read_end], "the watcher outlived the session")
        _, status = os.waitpid(watcher, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), 0)
        self.assertEqual(os.waitpid(owner, os.WNOHANG), (0, 0), "the owner was stopped")


class TestClose(ConnectCase):
    def close(self, runner: RecordingRunner) -> tuple[int, str, str]:
        return self.run_cli("close", "uat", "--dir", self.dir, runner=runner)

    def test_stops_a_live_session_group_and_drops_the_record(self) -> None:
        self.record()
        runner = RecordingRunner({("ps", "-o", "args=", "-p", "999"): Result(0, stdout=SESSION_ARGS)})
        code, _, err = self.close(runner)
        self.assertEqual(code, 0)
        self.assertIn(["kill", "--", "-999"], runner.calls)
        self.assertIn("stopped the tunnel", err)
        self.assertIsNone(self.recorded())

    def test_with_no_record_it_says_so_and_exits_0(self) -> None:
        runner = RecordingRunner()
        code, _, err = self.close(runner)
        self.assertEqual(code, 0)
        self.assertIn("no tunnel was open", err)
        self.assertEqual(runner.calls, [])

    def test_a_dead_session_signals_nothing(self) -> None:
        self.record()
        runner = RecordingRunner({("kill", "-0"): Result(1)})
        code, _, err = self.close(runner)
        self.assertEqual(code, 0)
        self.assertIn("no tunnel was open", err)
        self.assertEqual(runner.calls, [["kill", "-0", "999"]])
        self.assertIsNone(self.recorded())

    def test_another_environments_tunnel_is_left_alone(self) -> None:
        self.record()
        other = SESSION_ARGS.replace("localPortNumber=7443", "localPortNumber=6443")
        runner = RecordingRunner({("ps", "-o", "args=", "-p", "999"): Result(0, stdout=other)})
        code, _, err = self.close(runner)
        self.assertEqual(code, 0)
        self.assertNotIn(["kill", "--", "-999"], runner.calls)
        self.assertIn("no tunnel was open", err)

    def test_a_bad_record_signals_nothing(self) -> None:
        for content in ("0", "garbage"):
            with self.subTest(content=content):
                with open(os.path.join(self.dir, "session.pid"), "w") as fh:
                    _ = fh.write(content)
                runner = RecordingRunner()
                code, _, _ = self.close(runner)
                self.assertEqual(code, 0)
                self.assertEqual(runner.calls, [])
                self.assertIsNone(self.recorded())

    def test_an_unrelated_process_is_left_alone(self) -> None:
        self.record()
        runner = RecordingRunner({("ps", "-o", "args=", "-p", "999"): Result(0, stdout="vim notes.md\n")})
        code, _, err = self.close(runner)
        self.assertEqual(code, 0)
        self.assertNotIn(["kill", "--", "-999"], runner.calls)
        self.assertIn("no tunnel was open", err)
        self.assertIsNone(self.recorded())

    def test_an_environment_of_another_method_names_it(self) -> None:
        code, _, err = self.run_cli("close", "legacy")
        self.assertEqual(code, 2)
        self.assertIn("connects by tailnet", err)


if __name__ == "__main__":
    unittest.main()
