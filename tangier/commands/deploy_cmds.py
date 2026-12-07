"""`tangier deploy ...` — render, apply in two passes, wait, and roll back on failure.

Exit codes: 0 rolled out; 1 migration failure, rollout failure (rolled back),
or a stuck pod; 2 unknown env, bad config, missing kubectl, a failed `[deploy] digests`
lookup, or a render kubectl cannot read.
"""

from __future__ import annotations

import argparse
import json
import os
import string
import sys

from tangier.config import Config, DeployEnv, Workload, digest_var_for, version_var_for
from tangier.deploy import (
    DeployError,
    PodProblem,
    StuckPods,
    deployed_versions,
    envsubst_allowlist,
    find_crashing_pods,
    image_digests,
    job_outcome,
    migration_job_name,
    pods_matching,
    prior_version,
    render_argv,
    resolve_env,
    restorable,
    stale_pods,
    statefulset_snapshots,
    versions,
    workloads,
)
from tangier.github import write_summary
from tangier.manifests import (
    PASS_ONE_SELECTOR,
    find_workloads,
    inspect_argv,
    parse_objects,
    pass_one,
    split_documents,
)
from tangier.runner import Runner, Subprocess


def _runner(args: argparse.Namespace) -> Runner:
    return getattr(args, "runner", None) or Subprocess()


def deploy_vars(runner: Runner, cfg: Config, env: DeployEnv, head: str) -> dict[str, str]:
    """Every variable a deploy to `env` substitutes: its `vars`, the version tags, and the image digests when on."""
    version_vars = versions(cfg, head)
    return {**env.vars, **version_vars, **image_digests(runner, cfg, version_vars)}


def _render(runner: Runner, cfg: Config, env, subst_vars: dict[str, str]) -> str:
    """Render the overlay once, with image tags substituted.

    Rendered ONCE and held in memory: that is what makes pass 2 byte-identical
    to pass 1, so the Job re-apply is a genuine no-op. It also drops the
    tempfile and its three cleanup paths.

    An empty render is rejected. `pipe` reports the LAST stage's returncode
    (shell semantics without `pipefail`), so a failing `kubectl kustomize` still
    exits 0 through `envsubst` — and empty manifests would then be applied,
    ignored per the no-`set -e` rule, and reported as a successful deploy.
    """
    allowlist = envsubst_allowlist(cfg, env)
    if not allowlist:
        # envsubst with an empty SHELL-FORMAT substitutes nothing, so every
        # ${VAR} would reach kubectl literally.
        raise DeployError("no SHA buckets in config: nothing to substitute into the manifests")
    child_env = {**os.environ, **subst_vars}
    result = runner.pipe(render_argv(env, allowlist), env=child_env)
    if not result.ok:
        raise DeployError(f"failed to render {env.overlay}: {result.stderr.strip()}")
    if not result.stdout.strip():
        raise DeployError(f"rendering {env.overlay} produced no manifests")
    return result.stdout


def cmd_render(config: Config, args: argparse.Namespace) -> int:
    """Print the manifests a deploy would apply — how a human debugs an allowlist miss."""
    env = resolve_env(config, args.env)
    runner = _runner(args)
    print(_render(runner, config, env, deploy_vars(runner, config, env, args.head)), end="")
    return 0


def cmd_versions(config: Config, args: argparse.Namespace) -> int:
    env = resolve_env(config, args.env)
    for key, value in deploy_vars(_runner(args), config, env, args.head).items():
        print(f"{key}={value}")
    return 0


def compare_table(runner: Runner, config: Config, env, head: str) -> str:
    """The markdown build table, with an `old -> **new**` column for changed buckets.

    Reads the cluster, so it must run BEFORE any apply — pass 1 overwrites
    exactly the tags this compares against.

    Relocated here from changemap: it is the only kubectl dependency, and a
    tag/path tool shelling out to a cluster is the layering violation this
    extraction exists to fix.
    """
    current = {b: v for b, v in _bucket_versions(config, head).items() if not b.endswith("-base")}
    deployed = deployed_versions(runner, config, env.namespace)
    lines = ["## Package builds", "", "| Package | Build ID |", "|-----|-------|"]
    for bucket, version in current.items():
        if bucket in deployed and deployed[bucket] != version:
            lines.append(f"| {bucket} | {deployed[bucket]} -> **{version}** |")
        else:
            lines.append(f"| {bucket} | {version} |")
    return "\n".join(lines) + "\n"


def cmd_compare_env(config: Config, args: argparse.Namespace) -> int:
    """Print the build table for a live environment — a read-only diagnostic."""
    env = resolve_env(config, args.compare_env)
    print(compare_table(_runner(args), config, env, args.head), end="")
    return 0


def _bucket_versions(cfg: Config, head: str) -> dict[str, str]:
    from tangier.changemap import buckets, sha_for_bucket

    return {b: sha_for_bucket(cfg, b, head) for b in sorted(buckets(cfg))}


def cmd_deploy(config: Config, args: argparse.Namespace) -> int:
    env = resolve_env(config, args.env)
    runner = _runner(args)
    if runner.which("kubectl") is None:
        raise DeployError("kubectl not found on PATH")

    # Before the summary or any kubectl call, so a tag with no image stops the
    # deploy while nothing has been touched.
    subst_vars = deploy_vars(runner, config, env, args.head)
    ns = env.namespace
    targets = workloads(config)

    # BEFORE any apply: the table reads currently-deployed tags, which pass 1
    # overwrites — and a summary is most wanted when the deploy then fails.
    if getattr(args, "summary", False):
        table = compare_table(runner, config, env, args.head)
        # Falls back to stdout rather than silently doing nothing, so one
        # invocation works both on a runner and on a laptop.
        if not write_summary(table):
            print(table, end="")

    print(f"Deploying to {env.name} ({ns})...")
    manifests = _render(runner, config, env, subst_vars)

    objects, docs = _inspect(runner, manifests)

    # Read the prior tag BEFORE applying anything — once pass 1 lands, this
    # reads the new tag. Empty on a first-ever deploy.
    prior = prior_version(runner, env, config)
    # Likewise each StatefulSet, which a rollback applies back as it was.
    snapshots, unreadable = statefulset_snapshots(runner, config, ns)
    for name, error in unreadable.items():
        print(f"warning: could not read statefulset/{name}; a rollback cannot restore it: {error}", file=sys.stderr)

    job = migration_job_name(env, subst_vars)
    if job:
        # Pass 1: the migration Job and the ConfigMaps and Secrets it reads from the render.
        first = pass_one(docs, objects, ns)
        if not first:
            # The Job could never appear, so waiting for it would only burn the timeout.
            print(f"No `{PASS_ONE_SELECTOR}` objects in the render, so job/{job} cannot run")
            return 1
        result = runner.run(["kubectl", "apply", "-f", "-", "-n", ns], input=first)
        if not result.ok:
            # Logged and ignored, exactly as the bash fell through with no set -e.
            print(f"kubectl apply (pass 1) returned {result.returncode}", file=sys.stderr)

        print(f"Waiting for migration job/{job} (timeout {env.migration_timeout}s)...")
        if not _wait_for_migration(runner, config, ns, job, env.migration_timeout):
            # No rollback here: nothing has touched the Deployments yet, so the
            # old pods are still serving.
            print("Migration failed; recent logs:")
            _ = runner.run(["kubectl", "logs", "-n", ns, f"job/{job}", "--tail=200"], capture=False)
            return 1

    # Pass 2: everything, from the SAME render — so the Job re-apply is a no-op.
    result = runner.run(["kubectl", "apply", "-f", "-", "-n", ns], input=manifests)
    if not result.ok:
        print(f"kubectl apply (pass 2) returned {result.returncode}", file=sys.stderr)

    if not targets:
        print("warning: no [k8s.*] workloads are configured, so nothing to wait for", file=sys.stderr)
        return _run_after_hook(runner, config, env, subst_vars)

    if _wait_for_rollout(runner, config, ns, targets, _target_selectors(objects, targets, ns)):
        print("All workloads rolled out successfully")
        # ONLY on success: cutting a release for a version that was just rolled
        # back is worse than not cutting one.
        return _run_after_hook(runner, config, env, subst_vars)

    print("Rolling back")
    _rollback(runner, config, env, subst_vars, prior, targets, snapshots)
    return 1


def _inspect(runner: Runner, manifests: str) -> tuple[list[dict], list[str]]:
    """The render as JSON objects and as YAML documents, index-aligned.

    Runs before anything touches the cluster. A render kubectl cannot read
    would fail at apply too, so it stops the deploy here instead.
    """
    result = runner.run(inspect_argv(), input=manifests)
    if not result.ok:
        raise DeployError(f"kubectl could not read the rendered manifests: {result.stderr.strip()}")
    try:
        objects = parse_objects(result.stdout)
    except json.JSONDecodeError as e:
        raise DeployError(f"kubectl printed unreadable JSON for the rendered manifests: {e}") from e
    docs = split_documents(manifests)
    if len(docs) != len(objects):
        raise DeployError(f"the render has {len(docs)} YAML documents but kubectl read {len(objects)} objects")
    return objects, docs


def _target_selectors(objects: list[dict], targets: list[Workload], ns: str) -> list[dict]:
    """The pod selector of each target, from the render. Warns of a target the rollout cannot judge.

    A target the render lacks has no selector, so the rollout's pod checks
    cannot see its pods. A StatefulSet with `OnDelete` never passes
    `kubectl rollout status`, so the deploy will time out.
    """
    found = find_workloads(objects, targets, ns)
    for w in targets:
        obj = found.get(w)
        if obj is None:
            print(
                f"warning: {w.target} is not in the render; crash and stuck detection skip its pods",
                file=sys.stderr,
            )
        elif ((obj.get("spec") or {}).get("updateStrategy") or {}).get("type") == "OnDelete":
            print(
                f"warning: {w.target} uses updateStrategy OnDelete, which `kubectl rollout status` cannot wait on; "
                "this deploy will time out and roll back",
                file=sys.stderr,
            )
    return [(found[w].get("spec") or {}).get("selector") or {} for w in targets if w in found]


def _report_stuck(problems: list[PodProblem]) -> None:
    print("Pods cannot start:")
    for p in problems:
        print(f"  {p.pod} ({p.container}): {p.reason}" + (f": {p.message}" if p.message else ""))


def _wait_for_migration(runner: Runner, cfg: Config, ns: str, job: str, timeout: int) -> bool:
    """Poll the Job until it completes, fails, has a stuck pod, or times out.

    A poll loop rather than `kubectl wait`, so each tick can also look at the
    Job's pods. A Failed condition ends the wait at once instead of at the
    timeout, and so does a Job that is not there: pass 1 has already applied it,
    so NotFound means that apply failed. Any other failed `get` warns and polls on.
    """
    rollout = cfg.deploy.rollout
    stuck = StuckPods(rollout.stuck_grace)
    elapsed = 0
    while elapsed < timeout:
        got = runner.run(["kubectl", "get", "job", job, "-n", ns, "-o", "json"])
        if not got.ok:
            if "NotFound" in got.stderr:
                print(f"Migration job/{job} does not exist: {got.stderr.strip()}")
                return False
            print(f"warning: could not read job/{job} (exit {got.returncode}): {got.stderr.strip()}", file=sys.stderr)
        else:
            state, detail = job_outcome(got.stdout)
            if state == "Complete":
                return True
            if state == "Failed":
                print(f"Migration job/{job} failed: {detail}")
                return False

        pods = runner.run(["kubectl", "get", "pods", "-n", ns, "-l", f"job-name={job}", "-o", "json"])
        if not pods.ok:
            print(
                f"warning: could not list job pods (exit {pods.returncode}); stuck detection degraded", file=sys.stderr
            )
        problems = stuck.observe(pods.stdout, elapsed) if pods.ok else []
        if problems:
            _report_stuck(problems)
            return False

        runner.sleep(rollout.poll_interval)
        elapsed += rollout.poll_interval

    print(f"Migration timed out after {timeout}s")
    return False


def _run_after_hook(runner: Runner, cfg: Config, env, subst_vars: dict[str, str]) -> int:
    """Run `[deploy] after`, if configured. Returns the deploy's exit code.

    The argv was split at parse time; each token is substituted here against
    `ENV` plus the deploy variables. `safe_substitute` leaves an unknown
    `${...}` alone rather than raising — a hook is a side errand, and a typo in
    one should not fail a deploy that has already rolled out.
    """
    hook = cfg.deploy.after
    if hook is None:
        return 0
    mapping = {"ENV": env.name, **subst_vars}
    argv = [string.Template(token).safe_substitute(mapping) for token in hook.argv]
    print(f"Running post-deploy hook: {' '.join(argv)}")
    result = runner.run(argv, capture=False, env={**os.environ, **subst_vars, "ENV": env.name})
    if result.ok:
        return 0
    if hook.fatal:
        print(f"post-deploy hook failed (exit {result.returncode})", file=sys.stderr)
        return result.returncode
    print(f"post-deploy hook failed (exit {result.returncode}); non-fatal", file=sys.stderr)
    return 0


def _wait_for_rollout(runner: Runner, cfg: Config, ns: str, targets: list[Workload], selectors: list[dict]) -> bool:
    """Poll until rolled out, crash-looping, stuck, or timed out.

    The crash and stuck checks look only at pods the targets' `selectors`
    match, so another app's broken pod in the namespace cannot roll this one back.

    Elapsed time advances off the value handed to `runner.sleep`, never a real
    clock — so a 600s timeout costs microseconds under a fake runner.
    """
    rollout = cfg.deploy.rollout
    stuck = StuckPods(rollout.stuck_grace)
    elapsed = 0
    while elapsed < rollout.max_wait:
        if runner.run(["kubectl", "rollout", "status", *(w.target for w in targets), "-n", ns, "--timeout=1s"]).ok:
            return True

        pods = runner.run(["kubectl", "get", "pods", "-n", ns, "-o", "json"])
        if not pods.ok:
            # Detection is off for this tick; say so rather than silently
            # burning the whole timeout on a rollout that is already crashing.
            print(f"warning: could not list pods (exit {pods.returncode}); crash detection degraded", file=sys.stderr)
        scoped = pods_matching(pods.stdout, selectors)
        crashing = find_crashing_pods(scoped, rollout.crash_threshold)
        if crashing:
            print("Crash-looping pods detected:")
            for p in crashing:
                print(f"  {p.pod} ({p.container}): {p.reason}, {p.restarts} restarts")
            _ = runner.run(["kubectl", "get", "pods", "-n", ns], capture=False)
            return False
        problems = stuck.observe(scoped, elapsed) if pods.ok else []
        if problems:
            _report_stuck(problems)
            return False

        runner.sleep(rollout.poll_interval)
        elapsed += rollout.poll_interval

    print(f"Rollout timed out after {rollout.max_wait}s")
    return False


def _rollback(
    runner: Runner,
    cfg: Config,
    env,
    subst_vars: dict[str, str],
    prior: str,
    targets: list[Workload],
    snapshots: dict[str, dict | None],
) -> None:
    """Re-run the prior-tag migration if applicable, undo each Deployment, then restore each StatefulSet.

    The prior-tag re-migration is a no-op under additive-only schemas, and
    load-bearing for future data migrations tied to a schema version.
    """
    bucket = env.migration_version_bucket
    prior_vars = _prior_vars(runner, cfg, subst_vars, bucket, prior) if bucket and prior else None
    if prior_vars is not None:
        prior_job = migration_job_name(env, prior_vars)
        if prior_job:
            print(f"Running prior-tag migration {prior_job} before rollout undo")
            _ = runner.run(["kubectl", "delete", "job", prior_job, "-n", env.namespace, "--ignore-not-found"])
            rendered = _render(runner, cfg, env, prior_vars)
            _ = runner.run(
                ["kubectl", "apply", "-f", "-", "-n", env.namespace, "-l", PASS_ONE_SELECTOR], input=rendered
            )
            waited = runner.run(
                [
                    "kubectl",
                    "wait",
                    "--for=condition=complete",
                    f"--timeout={cfg.deploy.rollout.rollback_migration_timeout}s",
                    f"job/{prior_job}",
                    "-n",
                    env.namespace,
                ]
            )
            if not waited.ok:
                print("Prior-tag migration failed; proceeding with rollout undo")

    # One at a time, in configured order. `rollout undo` on a StatefulSet
    # needs `controllerrevisions`, which a tenant deploy role lacks, so
    # StatefulSets are restored from their pre-deploy copy instead.
    for w in targets:
        if w.kind == "Deployment":
            _ = runner.run(["kubectl", "rollout", "undo", w.target, "-n", env.namespace], capture=False)
    for w in targets:
        if w.kind != "StatefulSet":
            continue
        if w.name in snapshots:
            _restore_statefulset(runner, env.namespace, w.name, snapshots[w.name])
        else:
            print(f"warning: no pre-deploy copy of {w.target}; restore it by hand", file=sys.stderr)


def _restore_statefulset(runner: Runner, ns: str, name: str, saved: dict | None) -> None:
    """Apply `saved` back over statefulset/`name`, then delete its pods stuck on the failed revision.

    The delete is Kubernetes' "forced rollback": with the default `OrderedReady`
    policy, the controller waits for a broken pod to become Ready before it
    replaces it, which never happens. Restoring the template alone leaves the app down.
    """
    if saved is None:
        print(f"statefulset/{name} did not exist before the deploy; leaving it as the deploy left it")
        return
    print(f"Restoring statefulset/{name} as it was before the deploy")
    applied = runner.run(["kubectl", "apply", "-f", "-", "-n", ns], input=json.dumps(restorable(saved)))
    if not applied.ok:
        print(
            f"warning: could not restore statefulset/{name} (exit {applied.returncode}): {applied.stderr.strip()}",
            file=sys.stderr,
        )
        return
    revision = (saved.get("status") or {}).get("updateRevision", "")
    pods = runner.run(["kubectl", "get", "pods", "-n", ns, "-o", "json"])
    if not pods.ok:
        print(
            f"warning: could not list pods of statefulset/{name} (exit {pods.returncode}); "
            f"delete its pods not on revision {revision} by hand",
            file=sys.stderr,
        )
        return
    stale = stale_pods(pods.stdout, saved)
    if not stale:
        return
    print(f"Deleting pods of statefulset/{name} on the failed revision: {', '.join(stale)}")
    deleted = runner.run(["kubectl", "delete", "pod", *stale, "-n", ns])
    if not deleted.ok:
        print(
            f"warning: could not delete pods (exit {deleted.returncode}): {deleted.stderr.strip()}\n"
            f"  statefulset/{name} stays down until they go. Delete them by hand: "
            f"kubectl delete pod {' '.join(stale)} -n {ns}",
            file=sys.stderr,
        )


def _prior_vars(
    runner: Runner, cfg: Config, subst_vars: dict[str, str], bucket: str, prior: str
) -> dict[str, str] | None:
    """The deploy variables with the migration bucket set back to its prior tag.

    None when there is nothing to re-run: the prior tag is the one being
    deployed, or its digest cannot be resolved. The digest is replaced along
    with the tag — keeping the new digest would make the kubelet pull the new
    code under the old Job name.
    """
    var = version_var_for(bucket)
    if prior == subst_vars.get(var, ""):
        return None
    prior_vars = {**subst_vars, var: prior}
    if digest_var_for(bucket) in subst_vars:
        try:
            prior_vars |= image_digests(runner, cfg, prior_vars, only=[bucket])
        except DeployError as e:
            print(f"Prior-tag digest lookup failed; skipping prior-tag migration\n{e}", file=sys.stderr)
            return None
    return prior_vars


def add_parsers(sub: argparse._SubParsersAction) -> None:
    dp = sub.add_parser("deploy", help="render and apply k8s manifests for the current image tags")
    _ = dp.add_argument("env", nargs="?", help="environment name from [deploy.<env>]")
    _ = dp.add_argument("--head", default="HEAD")
    _ = dp.add_argument("--render", metavar="ENV", help="print the manifests a deploy would apply, then exit")
    _ = dp.add_argument("--versions", metavar="ENV", help="print the deploy variables, then exit")
    _ = dp.add_argument(
        "--compare-env",
        metavar="ENV",
        help="markdown build table comparing computed tags against a live environment",
    )
    _ = dp.add_argument(
        "--summary",
        action="store_true",
        help="write the build table to $GITHUB_STEP_SUMMARY (or stdout) before deploying",
    )
    dp.set_defaults(func=_dispatch)


def _dispatch(config: Config, args: argparse.Namespace) -> int:
    """Route the mutually-exclusive read-only modes before the deploying one."""
    # Rejected rather than ignored: `--summary` decorates a deploy, and silently
    # dropping it from a read-only mode would look like it had run.
    if args.summary and (args.render or args.versions or args.compare_env):
        print("error: --summary cannot be combined with --render/--versions/--compare-env", file=sys.stderr)
        return 2
    if args.render:
        args.env = args.render
        return cmd_render(config, args)
    if args.versions:
        args.env = args.versions
        return cmd_versions(config, args)
    if args.compare_env:
        return cmd_compare_env(config, args)
    if not args.env:
        print("error: an environment is required (or use --render/--versions/--compare-env)", file=sys.stderr)
        return 2
    return cmd_deploy(config, args)
