"""Two-pass kustomize deploy with migration gating, crash detection and rollback.

Ported from a bash script that deliberately had no `set -e`. That is preserved:
`kubectl apply` returncodes are logged and ignored exactly as the bash fell
through, so a partial apply proceeds and is caught at rollout-status. Changing
that is a behaviour change on the riskiest path and deserves its own task.

No module here imports `time` or `subprocess` — everything external goes
through a Runner, and the poll loop's clock advances off the value passed to
`runner.sleep(...)`.
"""

from __future__ import annotations

import json
import string
from dataclasses import dataclass

from tangier.changemap import buckets, sha_for_bucket
from tangier.config import Config, DeployEnv, Workload, digest_var_for, version_var_for
from tangier.image import digest_argv, image_ref, parse_image_tag
from tangier.manifests import selects
from tangier.runner import Runner


class DeployError(RuntimeError):
    """A problem that should exit non-zero before touching the cluster."""


def resolve_env(cfg: Config, name: str) -> DeployEnv:
    """Look up an environment by name.

    An unknown name is an error listing the known ones. The bash treated any
    argument but `prod` as uat, so a one-character workflow typo silently
    retargeted an environment *and succeeded*.
    """
    env = cfg.deploy.envs.get(name)
    if env is None:
        known = ", ".join(sorted(cfg.deploy.envs)) or "(none configured)"
        raise DeployError(f"unknown environment: {name} (known: {known})")
    return env


def versions(cfg: Config, head: str = "HEAD") -> dict[str, str]:
    """Every bucket's version variable -> content hash."""
    return {version_var_for(b): sha_for_bucket(cfg, b, head) for b in sorted(buckets(cfg))}


def envsubst_allowlist(cfg: Config, env: DeployEnv) -> str:
    """The `envsubst` variable allowlist for `env`, derived from config.

    Every bucket's version variable, plus the names in `env`'s `vars`, sorted. envsubst treats it as a set, so the
    order is cosmetic — sorted just makes it diffable. Deriving it removes the
    hand-maintained duplicate that had to be edited in two places whenever a
    service was added.

    With `[deploy] digests` on, each image bucket's digest variable is listed
    too. With it off they stay out, so a stray `${X_DIGEST}` reaches kubectl
    literally and fails visibly rather than becoming an empty string.
    """
    names = [version_var_for(b) for b in buckets(cfg)]
    if cfg.deploy.digests:
        names += [digest_var_for(b) for b in cfg.images]
    names += env.vars
    return " ".join(f"${name}" for name in sorted(names))


def image_digests(
    runner: Runner, cfg: Config, version_vars: dict[str, str], only: list[str] | None = None
) -> dict[str, str]:
    """Each image bucket's digest variable -> `sha256:...`, or `{}` when `[deploy] digests` is off.

    Only buckets with an `[image.<bucket>]` table have an image to look up; a
    bucket without one hashes but is never pushed. `only` narrows the lookup to
    some of those buckets, which is how a rollback resolves just the prior tag.

    Every failure is collected before raising, so one error names every
    failing `<bucket>:<tag>`.
    """
    selected = sorted(only if only is not None else cfg.images)
    if not cfg.deploy.digests or not selected:
        return {}
    if runner.which("regctl") is None:
        raise DeployError("`[deploy] digests` is on but regctl is not on PATH")
    out: dict[str, str] = {}
    failures: list[str] = []
    for bucket in selected:
        tag = version_vars[version_var_for(bucket)]
        result = runner.run(digest_argv(image_ref(cfg, bucket), tag))
        digest = result.stdout.strip()
        if not result.ok:
            failures.append(f"  {bucket}:{tag}: {result.stderr.strip() or f'exit {result.returncode}'}")
        elif not digest.startswith("sha256:"):
            failures.append(f"  {bucket}:{tag}: not a digest: {digest!r}")
        else:
            out[digest_var_for(bucket)] = digest
    if failures:
        raise DeployError(
            "could not resolve image digests. Check that each image was pushed, and that the "
            "deploy logged in to the registry (the deploy action's `registry-password` or "
            "`aws-role-arn` input):\n" + "\n".join(failures)
        )
    return out


def render_argv(env: DeployEnv, allowlist: str) -> list[list[str]]:
    """The `kubectl kustomize | envsubst` pipeline stages."""
    return [["kubectl", "kustomize", env.overlay], ["envsubst", allowlist]]


def migration_job_name(env: DeployEnv, version_vars: dict[str, str]) -> str | None:
    """The version-embedded migration Job name, or None if this env has no migration.

    `string.Template` rather than f-string interpolation so the config carries
    `${SMARTYPANTS_VERSION}` literally — which is what keeps the pass-2 re-apply
    a genuine no-op.

    An unresolved placeholder is an error. Left alone it produces a job name no
    cluster can have, and the deploy then waits out the whole migration timeout
    before failing as if the migration itself had broken.
    """
    if not env.migration_job:
        return None
    template = string.Template(env.migration_job)
    unresolved = [m.group("named") or m.group("braced") for m in template.pattern.finditer(env.migration_job)]
    missing = sorted({v for v in unresolved if v and v not in version_vars})
    if missing:
        known = ", ".join(sorted(version_vars)) or "(none)"
        raise DeployError(
            f"`[deploy.{env.name}].migration_job` references unknown "
            f"variable{'s' if len(missing) > 1 else ''} {', '.join(missing)} (known: {known})"
        )
    return template.safe_substitute(version_vars)


@dataclass
class PodProblem:
    pod: str
    container: str
    reason: str
    restarts: int
    message: str = ""


def _pod_items(pods_json: str) -> list[dict]:
    try:
        data = json.loads(pods_json or "{}")
    except json.JSONDecodeError:
        return []
    return data.get("items", []) if isinstance(data, dict) else []


STUCK_REASONS = frozenset({"CreateContainerConfigError", "ImagePullBackOff", "ErrImagePull"})


class StuckPods:
    """Containers that cannot start and will not recover by waiting.

    The kubelet retries a missing ConfigMap or an unpullable image forever, so
    without this a wait burns its whole timeout. A short `grace` still lets a
    registry blip or a late secretmgr sync clear.

    The clock runs per (pod, container), not per reason: `ErrImagePull` and
    `ImagePullBackOff` alternate on one container. A container that leaves the
    stuck set is forgotten, so a later relapse starts a fresh clock.
    """

    def __init__(self, grace: int) -> None:
        self.grace = grace
        self._since: dict[tuple[str, str], int] = {}

    def observe(self, pods_json: str, elapsed: int) -> list[PodProblem]:
        """Record this tick's pods; return the containers stuck for at least `grace` seconds."""
        seen: dict[tuple[str, str], int] = {}
        problems: list[PodProblem] = []
        for item in _pod_items(pods_json):
            pod = item.get("metadata", {}).get("name", "")
            status = item.get("status", {})
            for key in ("initContainerStatuses", "containerStatuses"):
                for cs in status.get(key) or []:
                    waiting = cs.get("state", {}).get("waiting", {}) or {}
                    if waiting.get("reason") not in STUCK_REASONS:
                        continue
                    container = cs.get("name", "")
                    since = self._since.get((pod, container), elapsed)
                    seen[(pod, container)] = since
                    if elapsed - since >= self.grace:
                        problems.append(
                            PodProblem(
                                pod=pod,
                                container=container,
                                reason=waiting["reason"],
                                restarts=cs.get("restartCount", 0) or 0,
                                message=waiting.get("message", ""),
                            )
                        )
        self._since = seen
        return problems


def job_outcome(job_json: str) -> tuple[str, str]:
    """A `kubectl get job -o json` payload's state.

    `("Complete", "")`, `("Failed", reason and message)`, or `("", "")` while it runs.
    """
    try:
        conditions = json.loads(job_json or "{}").get("status", {}).get("conditions") or []
    except (json.JSONDecodeError, AttributeError):
        return "", ""
    for cond in conditions:
        if cond.get("status") != "True":
            continue
        if cond.get("type") == "Complete":
            return "Complete", ""
        if cond.get("type") == "Failed":
            return "Failed", ": ".join(p for p in (cond.get("reason", ""), cond.get("message", "")) if p) or "Failed"
    return "", ""


def pods_matching(pods_json: str, selectors: list[dict]) -> str:
    """The `kubectl get pods -o json` payload cut to the pods any of `selectors` matches.

    Scopes the rollout's crash and stuck checks to the deploy's own
    workloads, so a broken pod of another app in the namespace cannot fail
    the deploy and roll back healthy workloads.
    """
    items = [
        i
        for i in _pod_items(pods_json)
        if any(selects(s, i.get("metadata", {}).get("labels") or {}) for s in selectors)
    ]
    return json.dumps({"items": items})


def find_crashing_pods(pods_json: str, threshold: int) -> list[PodProblem]:
    """Flag pods whose containers are crash-looping past `threshold` restarts.

    Parsed in Python rather than shelled out because the original
    `jsonpath | grep | awk` pipeline is position-dependent: an empty
    `state.waiting.reason` shifts every subsequent field, so it silently
    mis-parses. The reason and the restart count must belong to the *same*
    container, which a field-offset scan cannot guarantee.

    This is the one place shell is replaced rather than wrapped, because the
    shell version is subtly wrong rather than merely ugly.
    """
    problems: list[PodProblem] = []
    for item in _pod_items(pods_json):
        name = item.get("metadata", {}).get("name", "")
        status = item.get("status", {})
        for key in ("containerStatuses", "initContainerStatuses"):
            for cs in status.get(key) or []:
                reason = (cs.get("state", {}).get("waiting", {}) or {}).get("reason", "")
                restarts = cs.get("restartCount", 0) or 0
                if reason in ("CrashLoopBackOff", "OOMKilled") and restarts >= threshold:
                    problems.append(
                        PodProblem(pod=name, container=cs.get("name", ""), reason=reason, restarts=restarts)
                    )
    return problems


def workloads(cfg: Config) -> list[Workload]:
    """Every configured Deployment, then every StatefulSet, each in bucket order."""
    every = [w for b in sorted(cfg.k8s) for w in cfg.k8s[b].workloads]
    return [w for w in every if w.kind == "Deployment"] + [w for w in every if w.kind == "StatefulSet"]


def _image_tag(containers: list[dict], container: str) -> str:
    """The tag of the image in `container`, or in the first container when none has that name."""
    chosen = next((c for c in containers if c.get("name") == container), containers[0])
    return parse_image_tag(chosen.get("image", ""))


def prior_version(runner: Runner, env: DeployEnv, cfg: Config) -> str:
    """The currently-deployed tag of the migration bucket, read BEFORE any apply.

    Ordering is load-bearing — once pass 1 applies, this reads the new tag.
    Empty on a first-ever deploy.
    """
    bucket = env.migration_version_bucket
    if not bucket:
        return ""
    spec = cfg.k8s.get(bucket)
    workload = spec.live_workload() if spec else None
    if workload is None:
        return ""
    jsonpath = f'{{.spec.template.spec.containers[?(@.name=="{spec.container}")].image}}'
    result = runner.run(
        ["kubectl", "get", workload.resource, workload.name, "-n", env.namespace, "-o", f"jsonpath={jsonpath}"]
    )
    if not result.ok:
        return ""
    return parse_image_tag(result.stdout.strip())


def deployed_versions(runner: Runner, cfg: Config, namespace: str) -> dict[str, str]:
    """bucket -> currently-deployed tag, for every configured bucket.

    Driven by `[k8s.*]` rather than a hand-maintained dict, which is what fixes
    the gap where a service present in the config was silently absent from the
    comparison. A bucket's tag comes from `K8sSpec.live_workload`.
    """
    live = {bucket: w for bucket, spec in cfg.k8s.items() if (w := spec.live_workload())}
    # The image-carrying container is not always first — that is what
    # `[k8s.*] container` exists to say — so index the raw containers and let
    # each bucket pick its own by name.
    containers: dict[Workload, list[dict]] = {}
    for kind in sorted({w.kind for w in live.values()}):
        names = [w.name for w in live.values() if w.kind == kind]
        result = runner.run(["kubectl", "get", kind.lower(), "-n", namespace, *names, "-o", "json"])
        if not result.ok:
            continue
        try:
            data = json.loads(result.stdout or "{}")
        except json.JSONDecodeError:
            continue
        for item in data.get("items", []):
            name = item.get("metadata", {}).get("name", "")
            containers[Workload(kind, name)] = (
                item.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
            )
    return {
        bucket: _image_tag(found, cfg.k8s[bucket].container)
        for bucket, w in live.items()
        if (found := containers.get(w))
    }


def statefulset_snapshots(runner: Runner, cfg: Config, namespace: str) -> tuple[dict[str, dict | None], dict[str, str]]:
    """Each configured StatefulSet as the cluster holds it now, read BEFORE any apply.

    Returns the copies by name, and the names that could not be read with
    kubectl's error. A rollback applies the copies back. None means the
    StatefulSet did not exist, so there is nothing to restore.

    One `get` per StatefulSet, so one missing does not hide the others.
    """
    saved: dict[str, dict | None] = {}
    unreadable: dict[str, str] = {}
    for name in [w.name for w in workloads(cfg) if w.kind == "StatefulSet"]:
        result = runner.run(
            ["kubectl", "get", "statefulset", name, "-n", namespace, "-o", "json", "--ignore-not-found"]
        )
        if not result.ok:
            unreadable[name] = result.stderr.strip() or f"exit {result.returncode}"
            continue
        if not result.stdout.strip():
            saved[name] = None
            continue
        try:
            obj = json.loads(result.stdout)
        except json.JSONDecodeError as e:
            unreadable[name] = f"unreadable JSON: {e}"
            continue
        saved[name] = obj
    return saved, unreadable


# Metadata the API server sets. Applying it back is rejected or fights the server.
_SERVER_METADATA = ("resourceVersion", "uid", "creationTimestamp", "generation", "managedFields", "selfLink")
_LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"


def restorable(obj: dict) -> dict:
    """A live object cut to what `kubectl apply` can put back: no `status`, no server-set metadata.

    The last-applied annotation goes too: apply writes a fresh one from this object.
    """
    out = {k: v for k, v in obj.items() if k != "status"}
    meta = {k: v for k, v in (obj.get("metadata") or {}).items() if k not in _SERVER_METADATA}
    annotations = {k: v for k, v in (meta.get("annotations") or {}).items() if k != _LAST_APPLIED}
    if annotations:
        meta["annotations"] = annotations
    else:
        meta.pop("annotations", None)
    out["metadata"] = meta
    return out


def _ready(pod: dict) -> bool:
    conditions = (pod.get("status") or {}).get("conditions") or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def stale_pods(pods_json: str, saved: dict) -> list[str]:
    """The pods of StatefulSet `saved` that are not Ready and run neither of its revisions.

    A Ready pod is left alone: the controller rolls it back by itself. So is a
    pod another controller owns, a pod with no `controller-revision-hash`, and
    every pod when `saved` records no revision.
    """
    name = (saved.get("metadata") or {}).get("name", "")
    status = saved.get("status") or {}
    revisions = {r for r in (status.get("currentRevision"), status.get("updateRevision")) if r}
    if not revisions:
        return []
    selector = (saved.get("spec") or {}).get("selector") or {}
    out: list[str] = []
    for item in _pod_items(pods_matching(pods_json, [selector])):
        meta = item.get("metadata", {})
        owned = any(o.get("kind") == "StatefulSet" and o.get("name") == name for o in meta.get("ownerReferences") or [])
        current = (meta.get("labels") or {}).get("controller-revision-hash")
        if owned and current and current not in revisions and not _ready(item):
            out.append(meta.get("name", ""))
    return out
