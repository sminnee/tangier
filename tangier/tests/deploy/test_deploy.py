"""Deploy tests: the kubectl call sequence against a recording runner.

No test touches a cluster, and none imports `time` or `subprocess`. The poll
loop's clock advances off `runner.sleep`, so a 600s timeout costs microseconds.
"""

import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
import unittest.mock

from tangier import deploy as deploy_mod
from tangier.commands import deploy_cmds
from tangier.deploy import (
    DeployError,
    envsubst_allowlist,
    find_crashing_pods,
    migration_job_name,
    resolve_env,
    workloads,
)
from tangier.runner import Result
from tangier.tests.support import RecordingRunner, env_from, make_config, make_configmap, make_workload

CONFIG_TABLES = {
    "registry": {"url": "registry.example/ns"},
    "deploy.uat": {
        "namespace": "ns-uat",
        "overlay": "k8s/overlays/uat",
        "migration_timeout": 600,
        "migration_job": "core-migrate-${CORE_VERSION}",
        "migration_version_bucket": "core",
    },
    "deploy.prod": {
        "namespace": "ns-prod",
        "overlay": "k8s/overlays/prod",
        "migration_timeout": 3600,
        "migration_job": "core-migrate-${CORE_VERSION}",
        "migration_version_bucket": "core",
    },
    "deploy.rollout": {"max_wait": 600, "poll_interval": 10, "crash_threshold": 3},
    "k8s.core": {"deployments": ["core", "core-worker"], "container": "server"},
    "k8s.scanner": {"deployments": ["scanner"], "statefulsets": ["scanner-db"], "container": "worker"},
    "core": {"paths": ["service/core/**"], "sha": True},
    "scanner": {"paths": ["service/scanner/**"], "sha": True},
}


def _cfg(**overrides):
    tables = {**CONFIG_TABLES, **overrides}
    return make_config(**tables)


def _uat(cfg):
    return resolve_env(cfg, "uat")


def _args(runner, env="uat", **kw) -> argparse.Namespace:
    base = dict(env=env, head="HEAD", runner=runner, render=None, versions=None, compare_env=None, summary=False)
    base.update(kw)
    return argparse.Namespace(**base)


def _pods(*specs, key: str = "containerStatuses", labels: dict | None = None) -> str:
    """Build a `kubectl get pods -o json` payload.

    Each container is `(name, waiting reason, restarts)`, with an optional
    fourth item: the kubelet's waiting message. Pods carry the `core`
    Deployment's labels unless `labels` says otherwise.
    """
    items = []
    for pod, containers in specs:
        statuses = []
        for name, reason, restarts, *message in containers:
            waiting = {"reason": reason, "message": message[0]} if message else {"reason": reason}
            statuses.append({"name": name, "state": {"waiting": waiting} if reason else {}, "restartCount": restarts})
        meta = {"name": pod, "labels": {"app": "core"} if labels is None else labels}
        items.append({"metadata": meta, "status": {key: statuses}})
    return json.dumps({"items": items})


def _run(cfg, runner, **kw) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), unittest.mock.patch.object(deploy_mod, "sha_for_bucket", return_value="v2"):
        rc = deploy_cmds.cmd_deploy(cfg, _args(runner, **kw))
    return rc, buf.getvalue()


# A non-empty render: `_render` rejects empty output, because a failing
# `kubectl kustomize` still exits 0 through `envsubst` and empty manifests
# would otherwise be applied and reported as a successful deploy.
#
# The Job reads `env-config`, which the render supplies but does not label:
# pass 1 must carry it. `web-config` is read only by a Deployment, so pass 1
# leaves it to pass 2.
def _deployment(name: str, pod: dict) -> dict:
    """A Deployment whose selector is `app: <name>`."""
    obj = make_workload("Deployment", pod, name)
    obj["spec"]["selector"] = {"matchLabels": {"app": name}}
    return obj


def _statefulset(name: str, pod: dict) -> dict:
    """A StatefulSet whose selector is `app: <name>`."""
    obj = make_workload("StatefulSet", pod, name)
    obj["spec"]["selector"] = {"matchLabels": {"app": name}}
    return obj


MANIFEST_OBJECTS = [
    make_configmap("web-config"),
    make_configmap("env-config"),
    _deployment("core", env_from(("ConfigMap", "web-config"))),
    _deployment("core-worker", env_from()),
    _deployment("scanner", env_from()),
    make_workload("Job", env_from(("ConfigMap", "env-config")), "core-migrate-v2", labels={"migrate-step": "pre"}),
    _statefulset("scanner-db", env_from()),
]

LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"

# `kubectl get statefulset scanner-db -o json` before the deploy: the live
# object, with the fields the API server sets.
SAVED_DB = {
    "apiVersion": "apps/v1",
    "kind": "StatefulSet",
    "metadata": {
        "name": "scanner-db",
        "namespace": "ns-uat",
        "labels": {"app": "scanner-db"},
        "annotations": {LAST_APPLIED: "{}", "team": "data"},
        "resourceVersion": "42",
        "uid": "0000-1111",
        "creationTimestamp": "2026-01-01T00:00:00Z",
        "generation": 3,
        "managedFields": [{"manager": "kubectl"}],
    },
    "spec": {
        "selector": {"matchLabels": {"app": "scanner-db"}},
        "template": {"spec": {"containers": [{"name": "worker", "image": "r/ns/scanner:v1"}]}},
    },
    "status": {"updateRevision": "scanner-db-old", "currentRevision": "scanner-db-old", "replicas": 1},
}


def _db_pod(name: str, revision: str | None, *, ready: bool = False, owner: str = "scanner-db") -> dict:
    """A pod of the `scanner-db` StatefulSet's labels, owned by `owner`, on `revision`."""
    labels = {"app": "scanner-db"} | ({"controller-revision-hash": revision} if revision else {})
    return {
        "metadata": {"name": name, "labels": labels, "ownerReferences": [{"kind": "StatefulSet", "name": owner}]},
        "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}]},
    }


def _pod_list(*pods: dict) -> str:
    return json.dumps({"items": list(pods)})


def _render_of(objects) -> tuple[list[str], str]:
    """The YAML documents for `objects`, and the render that joins them. JSON is valid YAML."""
    docs = [json.dumps(o) + "\n" for o in objects]
    return docs, "---\n".join(docs)


MANIFEST_DOCS, MANIFESTS = _render_of(MANIFEST_OBJECTS)


def _as_json(objects) -> str:
    """What `kubectl annotate --local -o json` prints: one pretty-printed object per document."""
    return "\n".join(json.dumps(o, indent=4) for o in objects) + "\n"


def _job(*conditions: str) -> str:
    """A `kubectl get job -o json` payload with each named condition True."""
    return json.dumps({"status": {"conditions": [{"type": c, "status": "True"} for c in conditions]}})


INSPECT = ("kubectl", "annotate", "--local")
GET_JOB = ("kubectl", "get", "job")

# Canned responses for a fully successful deploy.
OK_RESPONSES = {
    ("envsubst",): Result(0, MANIFESTS),
    INSPECT: Result(0, _as_json(MANIFEST_OBJECTS)),
    GET_JOB: Result(0, _job("Complete")),
    # The rollback's prior-tag migration waits with `kubectl wait`.
    ("kubectl", "wait"): Result(0),
    ("kubectl", "rollout", "status"): Result(0),
    ("kubectl", "apply"): Result(0),
    ("kubectl", "get", "statefulset"): Result(0, json.dumps(SAVED_DB)),
}


class TestResolveEnv(unittest.TestCase):
    def test_unknown_environment_is_an_error(self) -> None:
        # The bash treated any argument but `prod` as uat, so a one-character
        # workflow typo silently retargeted an environment AND succeeded.
        with self.assertRaises(DeployError) as ctx:
            _ = resolve_env(_cfg(), "porduction")
        self.assertIn("porduction", str(ctx.exception))
        self.assertIn("uat", str(ctx.exception))

    def test_known_environments_resolve(self) -> None:
        self.assertEqual(resolve_env(_cfg(), "prod").namespace, "ns-prod")
        self.assertEqual(resolve_env(_cfg(), "uat").migration_timeout, 600)


class TestDerivation(unittest.TestCase):
    def test_allowlist_is_derived_and_sorted(self) -> None:
        # Derived from config rather than hand-maintained in two places.
        self.assertEqual(envsubst_allowlist(_cfg(), _uat(_cfg())), "$CORE_VERSION $SCANNER_VERSION")

    def test_workloads_list_deployments_then_statefulsets(self) -> None:
        cfg = _cfg(**{"k8s.core": {"deployments": ["core", "core-worker"], "statefulsets": ["core-db"]}})
        self.assertEqual(
            [w.target for w in workloads(cfg)],
            [
                "deployment/core",
                "deployment/core-worker",
                "deployment/scanner",
                "statefulset/core-db",
                "statefulset/scanner-db",
            ],
        )

    def test_migration_job_name_embeds_the_version(self) -> None:
        env = resolve_env(_cfg(), "uat")
        self.assertEqual(migration_job_name(env, {"CORE_VERSION": "v2"}), "core-migrate-v2")

    def test_env_without_a_migration_job_returns_none(self) -> None:
        cfg = _cfg(**{"deploy.uat": {"namespace": "ns", "overlay": "o"}})
        self.assertIsNone(migration_job_name(resolve_env(cfg, "uat"), {}))


class TestCrashDetection(unittest.TestCase):
    def test_flags_a_crashlooping_container_past_the_threshold(self) -> None:
        found = find_crashing_pods(_pods(("pod-a", [("server", "CrashLoopBackOff", 3)])), 3)
        self.assertEqual([(p.pod, p.restarts) for p in found], [("pod-a", 3)])

    def test_ignores_restarts_below_the_threshold(self) -> None:
        self.assertEqual(find_crashing_pods(_pods(("pod-a", [("server", "CrashLoopBackOff", 2)])), 3), [])

    def test_reason_and_count_must_be_the_same_container(self) -> None:
        # The jsonpath|grep|awk pipeline scanned fields by offset, so a healthy
        # container's high restart count could satisfy another's crash reason.
        payload = _pods(("pod-a", [("server", "CrashLoopBackOff", 1), ("sidecar", "", 9)]))
        self.assertEqual(find_crashing_pods(payload, 3), [])

    def test_empty_waiting_reason_does_not_shift_parsing(self) -> None:
        payload = _pods(("pod-a", [("init", "", 0), ("server", "OOMKilled", 5)]))
        found = find_crashing_pods(payload, 3)
        self.assertEqual([p.container for p in found], ["server"])

    def test_scans_init_containers_too(self) -> None:
        payload = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "pod-a"},
                        "status": {
                            "initContainerStatuses": [
                                {
                                    "name": "migrate",
                                    "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                                    "restartCount": 4,
                                }
                            ]
                        },
                    }
                ]
            }
        )
        self.assertEqual([p.container for p in find_crashing_pods(payload, 3)], ["migrate"])

    def test_healthy_and_malformed_payloads_are_quiet(self) -> None:
        self.assertEqual(find_crashing_pods(_pods(("pod-a", [("server", "", 0)])), 3), [])
        self.assertEqual(find_crashing_pods("", 3), [])
        self.assertEqual(find_crashing_pods("not json", 3), [])


class TestDeploySequence(unittest.TestCase):
    def test_two_pass_apply_from_one_render(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        rc, _out = _run(_cfg(), runner)
        self.assertEqual(rc, 0)

        # Exactly one kustomize render — that is what makes pass 2 byte-identical
        # to pass 1, so the Job re-apply is a genuine no-op.
        kustomize = [c for c in runner.calls if c[:2] == ["kubectl", "kustomize"]]
        self.assertEqual(len(kustomize), 1)

        applies = [c for c in runner.calls if c[:2] == ["kubectl", "apply"]]
        self.assertEqual(len(applies), 2)
        # Neither pass uses a label selector: tangier chooses pass 1's objects.
        self.assertTrue(all("-l" not in c for c in applies))
        # stdin goes to the inspect step, then pass 1, then pass 2. Pass 1 is
        # the Job's ConfigMap then the Job, in the render's own bytes, so pass 2
        # re-applies them unchanged. Pass 2 is the whole render.
        inspected, first, second = [s for s in runner.stdins if s is not None]
        self.assertEqual(inspected, MANIFESTS)
        self.assertEqual(first, MANIFEST_DOCS[1] + "---\n" + MANIFEST_DOCS[5])
        self.assertEqual(second, MANIFESTS)

    def test_ordering_prior_read_then_apply_then_wait_then_rollout(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        _rc, _out = _run(_cfg(), runner)
        seq = [" ".join(c[:3]) for c in runner.calls]
        get_prior = seq.index("kubectl get deployment")
        snapshot = seq.index("kubectl get statefulset")
        first_apply = seq.index("kubectl apply -f")
        wait = seq.index("kubectl get job")
        rollout = seq.index("kubectl rollout status")
        # The prior tag and the StatefulSet copy must be read BEFORE anything is applied.
        self.assertLess(get_prior, first_apply)
        self.assertLess(snapshot, first_apply)
        self.assertLess(first_apply, wait)
        self.assertLess(wait, rollout)

    def test_migration_failure_does_not_roll_back(self) -> None:
        # Nothing has touched the Deployments yet — old pods still serve.
        runner = RecordingRunner({**OK_RESPONSES, GET_JOB: Result(0, _job("Failed"))})
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("Migration failed", out)
        self.assertEqual([c for c in runner.calls if c[:3] == ["kubectl", "rollout", "undo"]], [])
        # Only pass 1 ran.
        self.assertEqual(len([c for c in runner.calls if c[:2] == ["kubectl", "apply"]]), 1)
        # Logs are printed to aid diagnosis.
        self.assertTrue(any(c[:2] == ["kubectl", "logs"] and "--tail=200" in c for c in runner.calls))

    def test_apply_failure_is_logged_and_ignored(self) -> None:
        # No implicit abort: the bash had no `set -e`, so a partial apply
        # proceeds and is caught at rollout-status.
        runner = RecordingRunner({**OK_RESPONSES, ("kubectl", "apply"): Result(1)})
        with contextlib.redirect_stderr(io.StringIO()):
            rc, _out = _run(_cfg(), runner)
        self.assertEqual(rc, 0)
        self.assertEqual(len([c for c in runner.calls if c[:2] == ["kubectl", "apply"]]), 2)

    def test_missing_kubectl_exits_before_touching_anything(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        runner.missing.add("kubectl")
        with self.assertRaises(DeployError):
            _ = _run(_cfg(), runner)
        self.assertEqual(runner.calls, [])


def _stuck(reason: str, message: str = "", container: str = "migrate") -> str:
    """One pod with one container waiting on `reason`."""
    return _pods(("pod-a", [(container, reason, 0, message)]))


class TestStuckPods(unittest.TestCase):
    def test_under_grace_reports_nothing(self) -> None:
        stuck = deploy_mod.StuckPods(grace=60)
        self.assertEqual(stuck.observe(_stuck("CreateContainerConfigError"), 0), [])
        self.assertEqual(stuck.observe(_stuck("CreateContainerConfigError"), 50), [])

    def test_past_grace_reports_with_the_kubelet_message(self) -> None:
        stuck = deploy_mod.StuckPods(grace=60)
        payload = _stuck("CreateContainerConfigError", 'secret "s" not found')
        _ = stuck.observe(payload, 0)
        found = stuck.observe(payload, 60)
        self.assertEqual(
            [(p.pod, p.container, p.message) for p in found], [("pod-a", "migrate", 'secret "s" not found')]
        )

    def test_image_pull_reason_flip_does_not_reset_the_clock(self) -> None:
        # The kubelet alternates these two on one container.
        stuck = deploy_mod.StuckPods(grace=60)
        _ = stuck.observe(_stuck("ErrImagePull"), 0)
        _ = stuck.observe(_stuck("ImagePullBackOff"), 30)
        self.assertEqual([p.reason for p in stuck.observe(_stuck("ErrImagePull"), 60)], ["ErrImagePull"])

    def test_recovery_forgets_the_container(self) -> None:
        stuck = deploy_mod.StuckPods(grace=60)
        _ = stuck.observe(_stuck("ImagePullBackOff"), 0)
        _ = stuck.observe(_pods(("pod-a", [("migrate", "", 0)])), 30)
        # Stuck again: a fresh clock starts here.
        self.assertEqual(stuck.observe(_stuck("ImagePullBackOff"), 40), [])
        self.assertEqual(stuck.observe(_stuck("ImagePullBackOff"), 90), [])
        self.assertEqual(len(stuck.observe(_stuck("ImagePullBackOff"), 100)), 1)

    def test_init_containers_are_watched(self) -> None:
        # An init container reading a missing ConfigMap is a common first-deploy stall.
        stuck = deploy_mod.StuckPods(grace=0)
        payload = _pods(("pod-a", [("wait-db", "CreateContainerConfigError", 0)]), key="initContainerStatuses")
        self.assertEqual([p.container for p in stuck.observe(payload, 0)], ["wait-db"])

    def test_other_reasons_are_not_stuck(self) -> None:
        stuck = deploy_mod.StuckPods(grace=0)
        self.assertEqual(stuck.observe(_stuck("ContainerCreating"), 0), [])


class TestFirstDeploy(unittest.TestCase):
    """A first deploy into an empty namespace fails fast and names the cause."""

    def test_unreadable_render_stops_before_touching_the_cluster(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, INSPECT: Result(1, "", "bad yaml")})
        with self.assertRaises(DeployError):
            _ = _run(_cfg(), runner)
        # It stops at the inspect step, before even the prior-tag read.
        self.assertEqual(tuple(runner.calls[-1][:3]), INSPECT)
        self.assertEqual([c for c in runner.calls if c[:2] == ["kubectl", "get"]], [])

    def test_document_and_object_counts_must_match(self) -> None:
        # Otherwise pass 1 could apply a different document than the one it chose.
        extra = _as_json([*MANIFEST_OBJECTS, make_configmap("extra")])
        runner = RecordingRunner({**OK_RESPONSES, INSPECT: Result(0, extra)})
        with self.assertRaises(DeployError) as ctx:
            _ = _run(_cfg(), runner)
        self.assertIn("7 YAML documents but kubectl read 8 objects", str(ctx.exception))
        self.assertEqual([c for c in runner.calls if c[:2] == ["kubectl", "apply"]], [])

    def test_no_labelled_objects_fails_before_waiting(self) -> None:
        objects = [make_workload("Job", env_from(), "core-migrate-v2")]
        _docs, render = _render_of(objects)
        runner = RecordingRunner(
            {**OK_RESPONSES, ("envsubst",): Result(0, render), INSPECT: Result(0, _as_json(objects))}
        )
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("migrate-step=pre", out)
        self.assertEqual([c for c in runner.calls if c[:2] == ["kubectl", "apply"]], [])
        self.assertEqual([c for c in runner.calls if c[:3] == list(GET_JOB)], [])

    def test_a_missing_job_fails_the_wait_at_once(self) -> None:
        # Pass 1 applied the Job, so NotFound means that apply failed.
        notfound = Result(1, "", 'Error from server (NotFound): jobs.batch "core-migrate-v2" not found')
        runner = RecordingRunner({**OK_RESPONSES, GET_JOB: notfound})
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("does not exist", out)
        self.assertEqual(runner.slept, [])

    def test_a_transient_job_read_failure_keeps_polling(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, GET_JOB: [Result(1, "", "timeout"), Result(0, _job("Complete"))]})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, _out = _run(_cfg(), runner)
        self.assertEqual(rc, 0)
        self.assertEqual(runner.slept, [10])
        self.assertIn("could not read job/core-migrate-v2", err.getvalue())

    def test_failed_job_fails_at_once_with_its_message(self) -> None:
        failed = json.dumps(
            {"status": {"conditions": [{"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"}]}}
        )
        runner = RecordingRunner({**OK_RESPONSES, GET_JOB: Result(0, failed)})
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("BackoffLimitExceeded", out)
        self.assertEqual(runner.slept, [])
        self.assertEqual(len([c for c in runner.calls if c[:2] == ["kubectl", "apply"]]), 1)

    def test_stuck_migration_pod_fails_after_grace(self) -> None:
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                GET_JOB: Result(0, _job()),
                ("kubectl", "get", "pods"): Result(0, _stuck("CreateContainerConfigError", 'secret "x" not found')),
            }
        )
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn('secret "x" not found', out)
        # The 60s default grace, not the 600s migration timeout.
        self.assertEqual(sum(runner.slept), 60)
        self.assertIn(
            ["kubectl", "get", "pods", "-n", "ns-uat", "-l", "job-name=core-migrate-v2", "-o", "json"], runner.calls
        )
        self.assertEqual(len([c for c in runner.calls if c[:2] == ["kubectl", "apply"]]), 1)

    def test_running_job_times_out(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, GET_JOB: Result(0, _job())})
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("timed out after 600s", out)
        self.assertEqual(sum(runner.slept), 600)

    def test_stuck_rollout_pod_rolls_back(self) -> None:
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "pods"): Result(
                    0, _stuck("ImagePullBackOff", "manifest unknown", container="server")
                ),
            }
        )
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("manifest unknown", out)
        self.assertIn("Rolling back", out)
        self.assertEqual(sum(runner.slept), 60)

    def test_another_apps_broken_pods_do_not_fail_the_rollout(self) -> None:
        # Only pods the target Deployments select count, for both checks.
        other = {"app": "someone-else"}
        stuck = _pods(("other-a", [("x", "ImagePullBackOff", 0)]), labels=other)
        crashing = _pods(("other-b", [("x", "CrashLoopBackOff", 9)]), labels=other)
        for payload in (stuck, crashing):
            with self.subTest(payload=payload):
                runner = RecordingRunner(
                    {
                        **OK_RESPONSES,
                        ("kubectl", "rollout", "status"): Result(1),
                        ("kubectl", "get", "pods"): Result(0, payload),
                    }
                )
                rc, out = _run(_cfg(), runner)
                self.assertEqual(rc, 1)
                self.assertIn("timed out after 600s", out)

    def test_a_statefulsets_crashing_pod_fails_the_rollout(self) -> None:
        crashing = _pods(("scanner-db-0", [("worker", "CrashLoopBackOff", 9)]), labels={"app": "scanner-db"})
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "pods"): Result(0, crashing),
            }
        )
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("scanner-db-0 (worker): CrashLoopBackOff", out)
        self.assertEqual(runner.slept, [])

    def test_an_on_delete_statefulset_warns(self) -> None:
        db = _statefulset("scanner-db", env_from())
        db["spec"]["updateStrategy"] = {"type": "OnDelete"}
        objects = [*MANIFEST_OBJECTS[:-1], db]
        _docs, render = _render_of(objects)
        runner = RecordingRunner(
            {**OK_RESPONSES, ("envsubst",): Result(0, render), INSPECT: Result(0, _as_json(objects))}
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            _rc, _out = _run(_cfg(), runner)
        self.assertIn("statefulset/scanner-db uses updateStrategy OnDelete", err.getvalue())

    def test_a_target_missing_from_the_render_warns(self) -> None:
        for missing, target in (("scanner", "deployment/scanner"), ("scanner-db", "statefulset/scanner-db")):
            with self.subTest(target=target):
                objects = [o for o in MANIFEST_OBJECTS if o["metadata"]["name"] != missing]
                _docs, render = _render_of(objects)
                runner = RecordingRunner(
                    {**OK_RESPONSES, ("envsubst",): Result(0, render), INSPECT: Result(0, _as_json(objects))}
                )
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    rc, _out = _run(_cfg(), runner)
                self.assertEqual(rc, 0)
                self.assertIn(f"{target} is not in the render", err.getvalue())


class TestAfterHookExecution(unittest.TestCase):
    """`[deploy] after` — runs on rollout success only, without a shell."""

    HOOK = {"deploy": {"after": "bin/sentry-release ${ENV} ${CORE_VERSION}"}}

    def _hook_calls(self, runner) -> list[list[str]]:
        return [c for c in runner.calls if c and c[0] == "bin/sentry-release"]

    def test_runs_on_success_with_env_and_versions_substituted(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        rc, _out = _run(_cfg(**self.HOOK), runner)
        self.assertEqual(rc, 0)
        # Substituted per token, after splitting — so ENV is one argument
        # whatever it contains.
        self.assertEqual(self._hook_calls(runner), [["bin/sentry-release", "uat", "v2"]])

    def test_does_not_run_when_the_rollout_fails(self) -> None:
        # Cutting a release for a version that was just rolled back is worse
        # than not cutting one.
        runner = RecordingRunner({**OK_RESPONSES, ("kubectl", "rollout", "status"): Result(1)})
        rc, _out = _run(_cfg(**self.HOOK), runner)
        self.assertEqual(rc, 1)
        self.assertEqual(self._hook_calls(runner), [])

    def test_does_not_run_when_the_migration_fails(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, GET_JOB: Result(0, _job("Failed"))})
        rc, _out = _run(_cfg(**self.HOOK), runner)
        self.assertEqual(rc, 1)
        self.assertEqual(self._hook_calls(runner), [])

    def test_non_fatal_failure_keeps_the_deploy_green(self) -> None:
        # Preserves askastro's `|| echo "(non-fatal)"`, so migrating that repo
        # is a config move with no behaviour change.
        runner = RecordingRunner({**OK_RESPONSES, ("bin/sentry-release",): Result(3)})
        with contextlib.redirect_stderr(io.StringIO()):
            rc, _out = _run(_cfg(**self.HOOK), runner)
        self.assertEqual(rc, 0)

    def test_fatal_failure_fails_the_deploy(self) -> None:
        cfg = _cfg(**{"deploy.after": {"cmd": "bin/sentry-release", "fatal": True}})
        runner = RecordingRunner({**OK_RESPONSES, ("bin/sentry-release",): Result(3)})
        with contextlib.redirect_stderr(io.StringIO()):
            rc, _out = _run(cfg, runner)
        self.assertEqual(rc, 3)

    def test_no_hook_configured_is_a_no_op(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        rc, _out = _run(_cfg(), runner)
        self.assertEqual(rc, 0)
        self.assertEqual(self._hook_calls(runner), [])

    def test_runs_after_the_rollout_completes(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        _rc, _out = _run(_cfg(**self.HOOK), runner)
        seq = [" ".join(c[:3]) for c in runner.calls]
        self.assertLess(seq.index("kubectl rollout status"), seq.index("bin/sentry-release uat v2"))


class TestRolloutAndRollback(unittest.TestCase):
    def test_no_workloads_skips_the_wait_and_succeeds(self) -> None:
        # `kubectl rollout status` with no resource always fails, so waiting
        # would burn max_wait and roll back a deploy that has applied.
        tables = {k: v for k, v in CONFIG_TABLES.items() if not k.startswith("k8s.")}
        runner = RecordingRunner(OK_RESPONSES)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, out = _run(make_config(**tables), runner)
        self.assertEqual(rc, 0)
        self.assertIn("nothing to wait for", err.getvalue())
        self.assertNotIn("Rolling back", out)
        self.assertEqual([c for c in runner.calls if c[:2] == ["kubectl", "rollout"]], [])
        self.assertEqual(len([c for c in runner.calls if c[:2] == ["kubectl", "apply"]]), 2)

    def test_rollout_retries_then_succeeds(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, ("kubectl", "rollout", "status"): [Result(1), Result(1), Result(0)]})
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 0)
        self.assertIn("All workloads rolled out successfully", out)
        self.assertEqual(runner.slept, [10, 10])

    def test_the_rollout_waits_on_statefulsets_too(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        _rc, _out = _run(_cfg(), runner)
        [status] = [c for c in runner.calls if c[:3] == ["kubectl", "rollout", "status"]]
        self.assertIn("deployment/core", status)
        self.assertIn("statefulset/scanner-db", status)

    def test_timeout_sleeps_the_full_budget_without_real_waiting(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, ("kubectl", "rollout", "status"): Result(1)})
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("timed out after 600s", out)
        self.assertEqual(sum(runner.slept), 600)

    def test_crash_detection_breaks_immediately_and_rolls_back(self) -> None:
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "pods"): Result(0, _pods(("pod-a", [("server", "CrashLoopBackOff", 3)]))),
            }
        )
        rc, out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("Crash-looping pods detected", out)
        # Breaks out at once rather than burning the full timeout.
        self.assertEqual(runner.slept, [])
        self.assertIn("Rolling back", out)

    def test_rollback_undoes_each_deployment_in_order(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, ("kubectl", "rollout", "status"): Result(1)})
        _rc, _out = _run(_cfg(), runner)
        undos = [c for c in runner.calls if c[:3] == ["kubectl", "rollout", "undo"]]
        # Deployments only: `rollout undo` on a StatefulSet needs `controllerrevisions`.
        self.assertEqual(
            [c[3] for c in undos],
            ["deployment/core", "deployment/core-worker", "deployment/scanner"],
        )

    def _failed(self, responses: dict | None = None) -> tuple[int, str, str, RecordingRunner]:
        """A deploy whose rollout times out, so it rolls back."""
        runner = RecordingRunner({**OK_RESPONSES, ("kubectl", "rollout", "status"): Result(1), **(responses or {})})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, out = _run(_cfg(), runner)
        return rc, out, err.getvalue(), runner

    def test_rollback_applies_the_saved_statefulset_without_server_fields(self) -> None:
        rc, out, _err, runner = self._failed()
        self.assertEqual(rc, 1)
        self.assertIn("Restoring statefulset/scanner-db as it was before the deploy", out)
        self.assertEqual(
            [c for c in runner.calls if c[:2] == ["kubectl", "apply"]][-1],
            ["kubectl", "apply", "-f", "-", "-n", "ns-uat"],
        )
        restored = json.loads([i for i in runner.stdins if i is not None][-1])
        self.assertEqual(
            restored,
            {
                "apiVersion": "apps/v1",
                "kind": "StatefulSet",
                "metadata": {
                    "name": "scanner-db",
                    "namespace": "ns-uat",
                    "labels": {"app": "scanner-db"},
                    "annotations": {"team": "data"},
                },
                "spec": SAVED_DB["spec"],
            },
        )

    def test_an_annotations_map_left_empty_is_dropped(self) -> None:
        saved = {**SAVED_DB, "metadata": {"name": "scanner-db", "annotations": {LAST_APPLIED: "{}"}}}
        _rc, _out, _err, runner = self._failed({("kubectl", "get", "statefulset"): Result(0, json.dumps(saved))})
        restored = json.loads([i for i in runner.stdins if i is not None][-1])
        self.assertEqual(restored["metadata"], {"name": "scanner-db"})

    def test_rollback_deletes_only_the_statefulsets_unready_pods_on_another_revision(self) -> None:
        pods = _pod_list(
            _db_pod("scanner-db-0", "scanner-db-old"),
            _db_pod("scanner-db-1", "scanner-db-new", ready=True),
            _db_pod("scanner-db-2", "scanner-db-new"),
            _db_pod("scanner-db-3", None),
            _db_pod("lookalike-0", "lookalike-new", owner="lookalike"),
        )
        rc, out, _err, runner = self._failed({("kubectl", "get", "pods"): Result(0, pods)})
        self.assertEqual(rc, 1)
        deletes = [c for c in runner.calls if c[:3] == ["kubectl", "delete", "pod"]]
        self.assertEqual(deletes, [["kubectl", "delete", "pod", "scanner-db-2", "-n", "ns-uat"]])
        self.assertIn("on the failed revision: scanner-db-2", out)

    def test_pods_on_the_saved_current_revision_are_kept(self) -> None:
        # A StatefulSet mid-rollout before the deploy has pods on both revisions.
        saved = {**SAVED_DB, "status": {"currentRevision": "scanner-db-older", "updateRevision": "scanner-db-old"}}
        pods = _pod_list(_db_pod("scanner-db-0", "scanner-db-older"))
        _rc, _out, _err, runner = self._failed(
            {
                ("kubectl", "get", "statefulset"): Result(0, json.dumps(saved)),
                ("kubectl", "get", "pods"): Result(0, pods),
            }
        )
        self.assertEqual([c for c in runner.calls if c[:3] == ["kubectl", "delete", "pod"]], [])

    def test_a_saved_copy_with_no_revision_deletes_no_pods(self) -> None:
        saved = {k: v for k, v in SAVED_DB.items() if k != "status"}
        _rc, _out, _err, runner = self._failed(
            {
                ("kubectl", "get", "statefulset"): Result(0, json.dumps(saved)),
                ("kubectl", "get", "pods"): Result(0, _pod_list(_db_pod("scanner-db-0", "scanner-db-new"))),
            }
        )
        self.assertEqual([c for c in runner.calls if c[:3] == ["kubectl", "delete", "pod"]], [])

    def test_a_failed_restore_deletes_no_pods(self) -> None:
        # Pods deleted under the failed template would come back on the broken revision.
        rc, _out, err, runner = self._failed(
            {
                ("kubectl", "apply"): [Result(0), Result(0), Result(1, "", "invalid")],
                ("kubectl", "get", "pods"): Result(0, _pod_list(_db_pod("scanner-db-0", "scanner-db-new"))),
            }
        )
        self.assertEqual(rc, 1)
        self.assertIn("could not restore statefulset/scanner-db", err)
        self.assertEqual([c for c in runner.calls if c[:3] == ["kubectl", "delete", "pod"]], [])

    def test_a_failed_pod_listing_after_the_restore_names_the_revision(self) -> None:
        rc, _out, err, _runner = self._failed({("kubectl", "get", "pods"): Result(1)})
        self.assertEqual(rc, 1)
        self.assertIn("delete its pods not on revision scanner-db-old by hand", err)

    def test_a_failed_pod_delete_names_the_pods_and_still_exits_1(self) -> None:
        pods = _pod_list(_db_pod("scanner-db-0", "scanner-db-new"))
        rc, _out, err, _runner = self._failed(
            {
                ("kubectl", "get", "pods"): Result(0, pods),
                ("kubectl", "delete", "pod"): Result(1, "", "pods is forbidden"),
            }
        )
        self.assertEqual(rc, 1)
        self.assertIn("pods is forbidden", err)
        self.assertIn("kubectl delete pod scanner-db-0 -n ns-uat", err)

    def test_a_statefulset_new_in_this_deploy_is_not_restored(self) -> None:
        # `--ignore-not-found` prints nothing for a missing object.
        rc, out, err, runner = self._failed({("kubectl", "get", "statefulset"): Result(0, "")})
        self.assertEqual(rc, 1)
        self.assertIn("statefulset/scanner-db did not exist before the deploy", out)
        self.assertEqual(err, "")
        # Pass 1 and pass 2 only: no restore apply.
        self.assertEqual(len([c for c in runner.calls if c[:2] == ["kubectl", "apply"]]), 2)
        self.assertEqual([c for c in runner.calls if c[:3] == ["kubectl", "delete", "pod"]], [])

    def test_an_unreadable_statefulset_warns_and_the_deploy_goes_on(self) -> None:
        rc, _out, err, runner = self._failed({("kubectl", "get", "statefulset"): Result(1, "", "forbidden")})
        self.assertEqual(rc, 1)
        self.assertIn("could not read statefulset/scanner-db; a rollback cannot restore it: forbidden", err)
        self.assertIn("no pre-deploy copy of statefulset/scanner-db; restore it by hand", err)
        self.assertEqual(len([c for c in runner.calls if c[:2] == ["kubectl", "apply"]]), 2)

    def test_prior_tag_migration_reads_a_statefulset_only_bucket(self) -> None:
        cfg = _cfg(**{"k8s.core": {"statefulsets": ["core-db"], "container": "server"}})
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                # The jsonpath read of the prior tag; the snapshot's `-o json` read keeps OK_RESPONSES' reply.
                ("kubectl", "get", "statefulset", "core-db", "-n", "ns-uat", "-o"): Result(0, "r/ns/core:v1"),
                ("kubectl", "get", "statefulset", "core-db", "-n", "ns-uat", "-o", "json"): Result(0, ""),
            }
        )
        with contextlib.redirect_stderr(io.StringIO()):
            _rc, out = _run(cfg, runner)
        self.assertIn("core-migrate-v1", out)

    def test_prior_tag_migration_runs_when_prior_differs(self) -> None:
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "deployment"): Result(0, "registry.example/ns/core:v1"),
            }
        )
        _rc, out = _run(_cfg(), runner)
        self.assertIn("core-migrate-v1", out)
        self.assertTrue(any(c[:3] == ["kubectl", "delete", "job"] and "core-migrate-v1" in c for c in runner.calls))
        # A second render happens for the prior-tag manifests.
        self.assertEqual(len([c for c in runner.calls if c[:2] == ["kubectl", "kustomize"]]), 2)

    def test_prior_tag_migration_skipped_when_unchanged(self) -> None:
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                # Prior tag equals the tag being deployed.
                ("kubectl", "get", "deployment"): Result(0, "registry.example/ns/core:v2"),
            }
        )
        _rc, _out = _run(_cfg(), runner)
        self.assertEqual([c for c in runner.calls if c[:3] == ["kubectl", "delete", "job"]], [])

    def test_prior_tag_migration_skipped_on_first_ever_deploy(self) -> None:
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "deployment"): Result(1, ""),
            }
        )
        _rc, _out = _run(_cfg(), runner)
        self.assertEqual([c for c in runner.calls if c[:3] == ["kubectl", "delete", "job"]], [])

    def test_prior_version_parsing_survives_a_registry_port(self) -> None:
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "deployment"): Result(0, "registry:5000/ns/core:v1"),
            }
        )
        _rc, out = _run(_cfg(), runner)
        # Not `5000`, which is what the old awk returned.
        self.assertIn("core-migrate-v1", out)

    def test_rollback_does_not_mutate_the_outer_versions(self) -> None:
        # The prior version must not leak into the manifests applied for any
        # other bucket — the bash isolated this with a subshell.
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "deployment"): Result(0, "registry.example/ns/core:v1"),
            }
        )
        with unittest.mock.patch.object(deploy_mod, "sha_for_bucket", return_value="v2"):
            vs = deploy_mod.versions(_cfg())
            before = dict(vs)
            _rc, _out = _run(_cfg(), runner)
            self.assertEqual(vs, before)

    def test_rollback_migration_timeout_comes_from_config(self) -> None:
        cfg = _cfg(
            **{
                "deploy.rollout": {
                    "max_wait": 600,
                    "poll_interval": 10,
                    "crash_threshold": 3,
                    "rollback_migration_timeout": 1800,
                }
            }
        )
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "deployment"): Result(0, "registry.example/ns/core:v1"),
            }
        )
        _rc, _out = _run(cfg, runner)
        waits = [" ".join(c) for c in runner.calls if c[:2] == ["kubectl", "wait"]]
        self.assertTrue(any("--timeout=1800s" in w for w in waits))


class TestReadOnlyModes(unittest.TestCase):
    def test_render_prints_manifests_and_runs_no_apply(self) -> None:
        # `pipe` reports the LAST stage's result, shell-style, so the response
        # is keyed on envsubst rather than kustomize.
        runner = RecordingRunner({("envsubst",): Result(0, "kind: Deployment\n")})
        buf = io.StringIO()
        with (
            contextlib.redirect_stdout(buf),
            unittest.mock.patch.object(deploy_mod, "sha_for_bucket", return_value="v2"),
        ):
            rc = deploy_cmds._dispatch(_cfg(), _args(runner, env=None, render="uat"))
        self.assertEqual(rc, 0)
        self.assertIn("kind: Deployment", buf.getvalue())
        self.assertEqual([c for c in runner.calls if c[:2] == ["kubectl", "apply"]], [])

    def test_versions_prints_the_env_var_lines(self) -> None:
        buf = io.StringIO()
        with (
            contextlib.redirect_stdout(buf),
            unittest.mock.patch.object(deploy_mod, "sha_for_bucket", return_value="v2"),
        ):
            rc = deploy_cmds._dispatch(_cfg(), _args(RecordingRunner(), env=None, versions="uat"))
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().splitlines(), ["CORE_VERSION=v2", "SCANNER_VERSION=v2"])

    def test_compare_env_covers_every_configured_bucket(self) -> None:
        # Driven by [k8s.*], so no bucket is silently absent from the table.
        payload = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "core"},
                        "spec": {"template": {"spec": {"containers": [{"image": "r/ns/core:v1"}]}}},
                    },
                    {
                        "metadata": {"name": "scanner"},
                        "spec": {"template": {"spec": {"containers": [{"image": "r/ns/scanner:v2"}]}}},
                    },
                ]
            }
        )
        runner = RecordingRunner({("kubectl", "get", "deployment"): Result(0, payload)})
        buf = io.StringIO()
        with (
            contextlib.redirect_stdout(buf),
            unittest.mock.patch.object(deploy_mod, "sha_for_bucket", return_value="v2"),
            unittest.mock.patch("tangier.changemap.sha_for_bucket", return_value="v2"),
        ):
            rc = deploy_cmds._dispatch(_cfg(), _args(runner, env=None, compare_env="uat"))
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        # core changed v1 -> v2; scanner is unchanged so renders bare.
        self.assertIn("| core | v1 -> **v2** |", out)
        self.assertIn("| scanner | v2 |", out)

    def _compare(self, cfg, responses) -> str:
        runner = RecordingRunner(responses)
        buf = io.StringIO()
        with (
            contextlib.redirect_stdout(buf),
            unittest.mock.patch.object(deploy_mod, "sha_for_bucket", return_value="v2"),
            unittest.mock.patch("tangier.changemap.sha_for_bucket", return_value="v2"),
        ):
            rc = deploy_cmds._dispatch(cfg, _args(runner, env=None, compare_env="uat"))
        self.assertEqual(rc, 0)
        return buf.getvalue()

    def test_compare_env_reads_deployment_and_statefulset_buckets(self) -> None:
        cfg = _cfg(**{"k8s.scanner": {"statefulsets": ["scanner-db"], "container": "worker"}})
        core = {"metadata": {"name": "core"}, "spec": {"template": {"spec": {"containers": [{"image": "r/core:v1"}]}}}}
        deployments = Result(0, json.dumps({"items": [core]}))
        statefulsets = Result(0, json.dumps({"items": [SAVED_DB]}))
        out = self._compare(
            cfg, {("kubectl", "get", "deployment"): deployments, ("kubectl", "get", "statefulset"): statefulsets}
        )
        self.assertIn("| core | v1 -> **v2** |", out)
        self.assertIn("| scanner | v1 -> **v2** |", out)
        # One kind's failed read does not hide the other's buckets.
        out = self._compare(
            cfg, {("kubectl", "get", "deployment"): deployments, ("kubectl", "get", "statefulset"): Result(1)}
        )
        self.assertIn("| core | v1 -> **v2** |", out)
        self.assertIn("| scanner | v2 |", out)

    def test_no_env_and_no_mode_exits_2(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            rc = deploy_cmds._dispatch(_cfg(), _args(RecordingRunner(), env=None))
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    _ = unittest.main()


class TestDeploySummary(unittest.TestCase):
    """`--summary` — the build table, emitted before anything is applied."""

    # A real `kubectl get deployment -o json` payload: core is on the old tag,
    # scanner is already on the computed one.
    DEPLOYED = {
        ("kubectl", "get", "deployment"): Result(
            0,
            json.dumps(
                {
                    "items": [
                        {
                            "metadata": {"name": "core"},
                            "spec": {
                                "template": {"spec": {"containers": [{"name": "server", "image": "r/ns/core:v1"}]}}
                            },
                        },
                        {
                            "metadata": {"name": "scanner"},
                            "spec": {
                                "template": {"spec": {"containers": [{"name": "worker", "image": "r/ns/scanner:v2"}]}}
                            },
                        },
                    ]
                }
            ),
        )
    }

    def _summarised(self, runner, **kw):
        """Run a deploy with the bucket hashes pinned, as the compare-env test does."""
        with unittest.mock.patch("tangier.changemap.sha_for_bucket", return_value="v2"):
            return _run(_cfg(), runner, **kw)

    def test_writes_to_the_step_summary_file_when_set(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, **self.DEPLOYED})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "summary.md")
            with unittest.mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": path}):
                rc, out = self._summarised(runner, summary=True)
            self.assertEqual(rc, 0)
            with open(path) as fh:
                written = fh.read()
        self.assertIn("## Package builds", written)
        # Written to the file, not duplicated onto stdout.
        self.assertNotIn("## Package builds", out)

    def test_falls_back_to_stdout_when_unset(self) -> None:
        # The whole point: askastro's unguarded `>> $GITHUB_STEP_SUMMARY` breaks
        # outside Actions. One invocation, one cluster read, works in both.
        runner = RecordingRunner({**OK_RESPONSES, **self.DEPLOYED})
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            rc, out = self._summarised(runner, summary=True)
        self.assertEqual(rc, 0)
        self.assertIn("## Package builds", out)

    def test_the_table_is_read_before_any_apply(self) -> None:
        # Pass 1 overwrites exactly the tags the table compares against.
        runner = RecordingRunner({**OK_RESPONSES, **self.DEPLOYED})
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            _rc, _out = self._summarised(runner, summary=True)
        seq = [" ".join(c[:3]) for c in runner.calls]
        self.assertLess(seq.index("kubectl get deployment"), seq.index("kubectl apply -f"))

    def test_shows_the_changed_marker_for_a_moved_bucket(self) -> None:
        # The deployed tag is `v1`; the computed one is whatever this tree
        # hashes to, so the assertion is on the marker, not on a literal hash.
        runner = RecordingRunner({**OK_RESPONSES, **self.DEPLOYED})
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            _rc, out = self._summarised(runner, summary=True)
        # core moved; scanner is already on the computed tag, so renders bare.
        self.assertIn("| core | v1 -> **v2** |", out)
        self.assertIn("| scanner | v2 |", out)

    def test_no_summary_flag_reads_no_table(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, **self.DEPLOYED})
        _rc, out = self._summarised(runner)
        self.assertNotIn("## Package builds", out)

    def test_rejects_combination_with_read_only_modes(self) -> None:
        for mode in ("render", "versions", "compare_env"):
            with self.subTest(mode=mode):
                args = _args(RecordingRunner(), env=None, summary=True, **{mode: "uat"})
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    rc = deploy_cmds._dispatch(_cfg(), args)
                self.assertEqual(rc, 2)
                self.assertIn("--summary", err.getvalue())


class TestRenderGuards(unittest.TestCase):
    def test_empty_render_is_an_error_not_a_successful_deploy(self) -> None:
        # `pipe` reports the LAST stage's returncode, so a failing
        # `kubectl kustomize` still exits 0 through `envsubst`. Without this
        # guard, empty manifests get applied, the returncode is ignored per the
        # no-`set -e` rule, rollout-status passes against unchanged deployments,
        # and a broken overlay reports success.
        runner = RecordingRunner({**OK_RESPONSES, ("envsubst",): Result(0, "")})
        with self.assertRaises(DeployError) as ctx:
            _ = _run(_cfg(), runner)
        self.assertIn("no manifests", str(ctx.exception))
        self.assertEqual([c for c in runner.calls if c[:2] == ["kubectl", "apply"]], [])

    def test_whitespace_only_render_is_also_rejected(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, ("envsubst",): Result(0, "\n  \n")})
        with self.assertRaises(DeployError):
            _ = _run(_cfg(), runner)

    def test_config_without_sha_buckets_is_an_error(self) -> None:
        # An empty envsubst allowlist substitutes NOTHING, so every ${VAR} would
        # reach kubectl literally.
        cfg = make_config(
            **{
                "deploy.uat": {"namespace": "ns", "overlay": "o"},
                "a": {"paths": ["a/**"], "touched": True},
            }
        )
        with self.assertRaises(DeployError) as ctx:
            _ = _run(cfg, RecordingRunner(OK_RESPONSES))
        self.assertIn("nothing to substitute", str(ctx.exception))


class TestMigrationJobValidation(unittest.TestCase):
    def test_unknown_variable_in_migration_job_raises(self) -> None:
        # Left alone this yields a job name no cluster can have, and the deploy
        # waits out the whole migration timeout before failing misleadingly.
        cfg = _cfg(
            **{
                "deploy.uat": {
                    "namespace": "ns",
                    "overlay": "o",
                    "migration_job": "core-migrate-${CORE_VERISON}",
                    "migration_version_bucket": "core",
                }
            }
        )
        with self.assertRaises(DeployError) as ctx:
            _ = migration_job_name(resolve_env(cfg, "uat"), {"CORE_VERSION": "v2"})
        self.assertIn("CORE_VERISON", str(ctx.exception))
        self.assertIn("CORE_VERSION", str(ctx.exception))


class TestDeployedVersionsContainerSelection(unittest.TestCase):
    def test_picks_the_configured_container_not_the_first(self) -> None:
        # `[k8s.*] container` exists precisely because the image-carrying
        # container is not always first; reading containers[0] reports a
        # sidecar's tag and the build table shows a spurious or missing change.
        payload = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "scanner"},
                        "spec": {
                            "template": {
                                "spec": {
                                    "containers": [
                                        {"name": "istio-proxy", "image": "r/ns/proxy:sidecar1"},
                                        {"name": "worker", "image": "r/ns/scanner:real9"},
                                    ]
                                }
                            }
                        },
                    }
                ]
            }
        )
        runner = RecordingRunner({("kubectl", "get", "deployment"): Result(0, payload)})
        got = deploy_mod.deployed_versions(runner, _cfg(), "ns-uat")
        self.assertEqual(got["scanner"], "real9")

    def test_falls_back_to_the_first_container_when_the_name_is_absent(self) -> None:
        payload = json.dumps(
            {
                "items": [
                    {
                        "metadata": {"name": "scanner"},
                        "spec": {"template": {"spec": {"containers": [{"name": "other", "image": "r/ns/s:v7"}]}}},
                    }
                ]
            }
        )
        runner = RecordingRunner({("kubectl", "get", "deployment"): Result(0, payload)})
        self.assertEqual(deploy_mod.deployed_versions(runner, _cfg(), "ns-uat")["scanner"], "v7")


class TestCrashDetectionDegradation(unittest.TestCase):
    def test_failed_pod_listing_warns(self) -> None:
        # Detection is off for that tick; silence would burn the full timeout on
        # a rollout that is already crash-looping.
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "pods"): Result(1, ""),
            }
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, _out = _run(_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("crash detection degraded", err.getvalue())


# An image for each SHA bucket, and `[deploy] digests` on or off.
IMAGE_TABLES = {
    "image.core": {"dockerfile": "service/core/Dockerfile"},
    "image.scanner": {"dockerfile": "service/scanner/Dockerfile"},
}

CORE_DIGEST = ("regctl", "image", "digest", "registry.example/ns/core:v2")
SCANNER_DIGEST = ("regctl", "image", "digest", "registry.example/ns/scanner:v2")
DIGEST_RESPONSES = {
    CORE_DIGEST: Result(0, "sha256:core2\n"),
    SCANNER_DIGEST: Result(0, "sha256:scanner2\n"),
}


def _digest_cfg(digests: bool = True, images=None, **overrides):
    tables = {"deploy": {"digests": digests}, **(IMAGE_TABLES if images is None else images)}
    return _cfg(**{**tables, **overrides})


def _kubectl_calls(runner) -> list[list[str]]:
    return [c for c in runner.calls if c[0] == "kubectl"]


# Every variable a deploy of this config can set. Named, not matched by suffix:
# the render env includes os.environ, and a runner may set any `*_VERSION`.
SUBST_VARS = {f"{b}_{kind}" for b in ("CORE", "SCANNER") for kind in ("VERSION", "DIGEST")}


def _subst(env) -> dict[str, str]:
    """The version and digest variables a render ran with."""
    return {k: v for k, v in env.items() if k in SUBST_VARS}


class TestImageDigests(unittest.TestCase):
    def test_allowlist_lists_the_digest_vars_only_when_on(self) -> None:
        self.assertEqual(
            envsubst_allowlist(_digest_cfg(), _uat(_digest_cfg())),
            "$CORE_DIGEST $CORE_VERSION $SCANNER_DIGEST $SCANNER_VERSION",
        )
        # Off, a stray `${X_DIGEST}` reaches kubectl literally and fails visibly.
        off = _digest_cfg(digests=False)
        self.assertEqual(envsubst_allowlist(off, _uat(off)), "$CORE_VERSION $SCANNER_VERSION")

    def test_only_buckets_with_an_image_get_a_digest(self) -> None:
        # A bucket with no `[image]` table hashes but is never pushed, so it has
        # no digest to look up.
        cfg = _digest_cfg(images={"image.core": IMAGE_TABLES["image.core"]})
        self.assertEqual(envsubst_allowlist(cfg, _uat(cfg)), "$CORE_DIGEST $CORE_VERSION $SCANNER_VERSION")
        runner = RecordingRunner({**OK_RESPONSES, **DIGEST_RESPONSES})
        rc, _out = _run(cfg, runner)
        self.assertEqual(rc, 0)
        self.assertEqual([c for c in runner.calls if c[0] == "regctl"], [list(CORE_DIGEST)])
        self.assertEqual(
            _subst(runner.pipe_envs[0]),
            {"CORE_VERSION": "v2", "SCANNER_VERSION": "v2", "CORE_DIGEST": "sha256:core2"},
        )

    def test_lookup_is_the_top_level_digest_with_no_platform(self) -> None:
        # The index digest of a multi-platform image, so the kubelet still
        # picks its own platform.
        runner = RecordingRunner({**OK_RESPONSES, **DIGEST_RESPONSES})
        rc, _out = _run(_digest_cfg(), runner)
        self.assertEqual(rc, 0)
        lookups = [c for c in runner.calls if c[0] == "regctl"]
        self.assertEqual(lookups, [list(CORE_DIGEST), list(SCANNER_DIGEST)])

    def test_render_env_carries_the_digests(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, **DIGEST_RESPONSES})
        _rc, _out = _run(_digest_cfg(), runner)
        self.assertEqual(
            _subst(runner.pipe_envs[0]),
            {
                "CORE_VERSION": "v2",
                "SCANNER_VERSION": "v2",
                "CORE_DIGEST": "sha256:core2",
                "SCANNER_DIGEST": "sha256:scanner2",
            },
        )

    def test_after_hook_gets_the_digests(self) -> None:
        cfg = _digest_cfg(deploy={"digests": True, "after": "bin/notify ${CORE_DIGEST}"})
        runner = RecordingRunner({**OK_RESPONSES, **DIGEST_RESPONSES})
        _rc, _out = _run(cfg, runner)
        self.assertIn(["bin/notify", "sha256:core2"], runner.calls)
        # The hook is the only call run with `ENV` set.
        hook_env = next(e for e in runner.envs if e and "ENV" in e)
        self.assertEqual(hook_env["CORE_DIGEST"], "sha256:core2")

    def test_versions_prints_the_digest_lines(self) -> None:
        buf = io.StringIO()
        runner = RecordingRunner(DIGEST_RESPONSES)
        with (
            contextlib.redirect_stdout(buf),
            unittest.mock.patch.object(deploy_mod, "sha_for_bucket", return_value="v2"),
        ):
            rc = deploy_cmds._dispatch(_digest_cfg(), _args(runner, env=None, versions="uat"))
        self.assertEqual(rc, 0)
        self.assertEqual(
            buf.getvalue().splitlines(),
            ["CORE_VERSION=v2", "SCANNER_VERSION=v2", "CORE_DIGEST=sha256:core2", "SCANNER_DIGEST=sha256:scanner2"],
        )

    def test_a_missing_tag_stops_before_any_kubectl_call(self) -> None:
        runner = RecordingRunner(
            {**OK_RESPONSES, **DIGEST_RESPONSES, SCANNER_DIGEST: Result(1, "", "manifest unknown")}
        )
        with self.assertRaises(DeployError) as ctx:
            _ = _run(_digest_cfg(), runner, summary=True)
        self.assertIn("scanner:v2", str(ctx.exception))
        self.assertIn("manifest unknown", str(ctx.exception))
        self.assertNotIn("core:v2", str(ctx.exception))
        # `--summary` reads the cluster too; it must not run either.
        self.assertEqual(_kubectl_calls(runner), [])

    def test_every_failure_is_named_in_one_error(self) -> None:
        runner = RecordingRunner({CORE_DIGEST: Result(1, "", "401 Unauthorized"), SCANNER_DIGEST: Result(1)})
        with self.assertRaises(DeployError) as ctx:
            _ = _run(_digest_cfg(), runner)
        message = str(ctx.exception)
        self.assertIn("registry-password", message)
        # One line per failing image; regctl's stderr, or the exit code without one.
        self.assertEqual(message.splitlines()[1:], ["  core:v2: 401 Unauthorized", "  scanner:v2: exit 1"])

    def test_missing_regctl_stops_before_any_kubectl_call(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, **DIGEST_RESPONSES})
        runner.missing.add("regctl")
        with self.assertRaises(DeployError) as ctx:
            _ = _run(_digest_cfg(), runner)
        self.assertIn("regctl", str(ctx.exception))
        self.assertEqual(runner.calls, [])

    def test_output_that_is_not_a_digest_is_rejected(self) -> None:
        runner = RecordingRunner({**OK_RESPONSES, **DIGEST_RESPONSES, CORE_DIGEST: Result(0, "oops\n")})
        with self.assertRaises(DeployError) as ctx:
            _ = _run(_digest_cfg(), runner)
        self.assertIn("core:v2", str(ctx.exception))
        self.assertEqual(_kubectl_calls(runner), [])

    def test_off_makes_no_regctl_calls(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        runner.missing.add("regctl")
        rc, _out = _run(_digest_cfg(digests=False), runner)
        self.assertEqual(rc, 0)
        self.assertEqual([c for c in runner.calls if c[0] == "regctl"], [])
        self.assertNotIn("CORE_DIGEST", runner.pipe_envs[0])


class TestImageDigestRollback(unittest.TestCase):
    PRIOR_DIGEST = ("regctl", "image", "digest", "registry.example/ns/core:v1")
    FAILING_ROLLOUT = {
        **OK_RESPONSES,
        **DIGEST_RESPONSES,
        ("kubectl", "rollout", "status"): Result(1),
        ("kubectl", "get", "deployment"): Result(0, "registry.example/ns/core:v1@sha256:core1"),
    }

    def test_prior_render_has_the_prior_tag_and_the_prior_digest(self) -> None:
        # Keeping the new digest would pull the new code under the old Job name.
        runner = RecordingRunner({**self.FAILING_ROLLOUT, self.PRIOR_DIGEST: Result(0, "sha256:core1\n")})
        _rc, out = _run(_digest_cfg(), runner)
        self.assertIn("core-migrate-v1", out)
        self.assertEqual(len(runner.pipe_envs), 2)
        # Other buckets keep the new deploy's values.
        self.assertEqual(
            _subst(runner.pipe_envs[1]),
            {
                "CORE_VERSION": "v1",
                "SCANNER_VERSION": "v2",
                "CORE_DIGEST": "sha256:core1",
                "SCANNER_DIGEST": "sha256:scanner2",
            },
        )

    def test_a_failed_prior_lookup_skips_the_migration_but_still_undoes(self) -> None:
        runner = RecordingRunner({**self.FAILING_ROLLOUT, self.PRIOR_DIGEST: Result(1, "", "manifest unknown")})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc, _out = _run(_digest_cfg(), runner)
        self.assertEqual(rc, 1)
        self.assertIn("Prior-tag digest lookup failed; skipping prior-tag migration", err.getvalue())
        self.assertEqual([c for c in runner.calls if c[:3] == ["kubectl", "delete", "job"]], [])
        self.assertEqual(len(runner.pipe_envs), 1)
        undos = [c[3] for c in runner.calls if c[:3] == ["kubectl", "rollout", "undo"]]
        self.assertEqual(undos, ["deployment/core", "deployment/core-worker", "deployment/scanner"])

    def test_a_migration_bucket_without_an_image_needs_no_prior_lookup(self) -> None:
        cfg = _digest_cfg(images={"image.scanner": IMAGE_TABLES["image.scanner"]})
        runner = RecordingRunner(self.FAILING_ROLLOUT)
        _rc, out = _run(cfg, runner)
        self.assertIn("core-migrate-v1", out)
        self.assertEqual([c for c in runner.calls if c[0] == "regctl"], [list(SCANNER_DIGEST)])
        self.assertEqual(_subst(runner.pipe_envs[1])["CORE_VERSION"], "v1")


# `[deploy.<env>] vars`: per-env values substituted beside the version variables.
VARS_UAT = {
    **CONFIG_TABLES["deploy.uat"],
    "migration_job": "core-migrate-${APP_HOST}-${CORE_VERSION}",
    "vars": {"APP_HOST": "uat2.example", "CDN_HOST": ""},
}


def _vars_cfg(**overrides):
    return _cfg(**{"deploy.uat": VARS_UAT, **overrides})


def _var_env(env) -> dict[str, str]:
    return {k: v for k, v in env.items() if k in ("APP_HOST", "CDN_HOST", "CORE_VERSION")}


class TestEnvVars(unittest.TestCase):
    def test_allowlist_lists_the_env_vars(self) -> None:
        cfg = _vars_cfg()
        self.assertEqual(envsubst_allowlist(cfg, _uat(cfg)), "$APP_HOST $CDN_HOST $CORE_VERSION $SCANNER_VERSION")
        # Another env's vars stay out of this env's render.
        self.assertEqual(envsubst_allowlist(cfg, resolve_env(cfg, "prod")), "$CORE_VERSION $SCANNER_VERSION")

    def test_render_env_carries_the_vars_including_an_empty_one(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        rc, _out = _run(_vars_cfg(), runner)
        self.assertEqual(rc, 0)
        # `""` is set, not dropped, so envsubst writes an empty value.
        self.assertEqual(
            _var_env(runner.pipe_envs[0]), {"APP_HOST": "uat2.example", "CDN_HOST": "", "CORE_VERSION": "v2"}
        )

    def test_migration_job_name_substitutes_a_var(self) -> None:
        runner = RecordingRunner(OK_RESPONSES)
        _rc, out = _run(_vars_cfg(), runner)
        self.assertIn("core-migrate-uat2.example-v2", out)

    def test_after_hook_gets_the_vars(self) -> None:
        cfg = _vars_cfg(deploy={"after": "bin/notify ${ENV} ${APP_HOST}"})
        runner = RecordingRunner(OK_RESPONSES)
        rc, _out = _run(cfg, runner)
        self.assertEqual(rc, 0)
        self.assertIn(["bin/notify", "uat", "uat2.example"], runner.calls)
        # The hook is the only call run with `ENV` set.
        hook_env = next(e for e in runner.envs if e and "ENV" in e)
        self.assertEqual(
            _var_env(hook_env) | {"ENV": hook_env["ENV"]},
            {"APP_HOST": "uat2.example", "CDN_HOST": "", "CORE_VERSION": "v2", "ENV": "uat"},
        )

    def test_prior_render_keeps_the_vars(self) -> None:
        runner = RecordingRunner(
            {
                **OK_RESPONSES,
                ("kubectl", "rollout", "status"): Result(1),
                ("kubectl", "get", "deployment"): Result(0, "registry.example/ns/core:v1"),
            }
        )
        _rc, out = _run(_vars_cfg(), runner)
        self.assertIn("core-migrate-uat2.example-v1", out)
        self.assertEqual(len(runner.pipe_envs), 2)
        self.assertEqual(
            _var_env(runner.pipe_envs[1]), {"APP_HOST": "uat2.example", "CDN_HOST": "", "CORE_VERSION": "v1"}
        )

    def test_versions_prints_the_vars(self) -> None:
        buf = io.StringIO()
        with (
            contextlib.redirect_stdout(buf),
            unittest.mock.patch.object(deploy_mod, "sha_for_bucket", return_value="v2"),
        ):
            rc = deploy_cmds._dispatch(_vars_cfg(), _args(RecordingRunner(), env=None, versions="uat"))
        self.assertEqual(rc, 0)
        self.assertEqual(
            buf.getvalue().splitlines(), ["APP_HOST=uat2.example", "CDN_HOST=", "CORE_VERSION=v2", "SCANNER_VERSION=v2"]
        )
