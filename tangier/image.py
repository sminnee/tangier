"""Content-addressed image tagging, building and compose rendering.

`build_argv` is **pure** — no Runner, no I/O, no environment lookups beyond the
secret-name check it is handed. That is what lets the buildx invocation be
asserted as a rendered command line rather than executed.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Literal

from tangier.changemap import buckets, sha_for_bucket
from tangier.config import Config, ImageSpec


class ImageError(RuntimeError):
    """A problem with an image operation that should exit non-zero."""


def image_ref(cfg: Config, bucket: str) -> str:
    """The registry path for a bucket's image, without a tag."""
    if not cfg.registry:
        raise ImageError("no `[registry] url` in config")
    return f"{cfg.registry}/{bucket}"


def destination_refs(cfg: Config, bucket: str, *, mirrors: bool = True) -> list[str]:
    """Every registry path a pushed image goes to: the primary first, then each mirror.

    Only the primary is ever read from. A mirror is a write-only copy.
    """
    primary = image_ref(cfg, bucket)
    if not mirrors:
        return [primary]
    return [primary, *(f"{mirror}/{bucket}" for mirror in cfg.registry_mirrors)]


def tag_for(cfg: Config, bucket: str, head: str = "HEAD") -> str:
    """The content hash that tags this bucket's image."""
    if bucket not in buckets(cfg):
        known = ", ".join(sorted(buckets(cfg))) or "(none)"
        raise ImageError(f"unknown bucket: {bucket} (known: {known})")
    return sha_for_bucket(cfg, bucket, head)


def parse_image_tag(image: str) -> str:
    """The tag from a full image reference.

    `awk -F: '{print $NF}'` returns `5000` for `registry:5000/ns/img` and the
    digest for a pinned image, after which a deploy deletes a nonsense Job and
    rolls back against garbage. The registry is one config edit away from having
    a port, so the split is done properly: only a colon in the final path
    segment introduces a tag, and a `@digest` is stripped first.
    """
    ref = image.split("@", 1)[0]
    last_slash = ref.rfind("/")
    last_colon = ref.rfind(":")
    if last_colon > last_slash:
        return ref[last_colon + 1 :]
    return ""


@dataclass
class SecretArg:
    """A buildx `--secret id=<id>,env=<ENV>` pair."""

    id: str
    env: str

    @classmethod
    def from_id(cls, secret_id: str) -> SecretArg:
        # build-github's convention: id `sentry_auth_token` reads the
        # `SENTRY_AUTH_TOKEN` environment variable.
        return cls(id=secret_id, env=secret_id.upper())


def resolve_secrets(
    spec_secrets: list[str],
    extra: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> list[SecretArg]:
    """Union config and CLI secrets, keeping only those present in the environment.

    Preserves build-github's guard: a secret whose variable is unset is silently
    omitted rather than passed empty. The value never enters Python — only the
    variable name reaches the command line.
    """
    environ = os.environ if env is None else env
    seen: set[str] = set()
    out: list[SecretArg] = []
    for secret_id in [*spec_secrets, *(extra or [])]:
        if secret_id in seen:
            continue
        seen.add(secret_id)
        arg = SecretArg.from_id(secret_id)
        if environ.get(arg.env):
            out.append(arg)
    return out


def platform_suffix(platform: str) -> str:
    """The tag suffix for a platform: `linux/arm64` gives `linux-arm64`."""
    return platform.replace("/", "-")


def leg_tag(tag: str, platform: str) -> str:
    """The tag one platform's leg pushes before `image merge` joins the legs."""
    return f"{tag}-{platform_suffix(platform)}"


def build_argv(
    spec: ImageSpec,
    ref: str,
    tag: str,
    *,
    push: bool = False,
    secrets: list[SecretArg] | None = None,
    mirrors: list[str] | None = None,
    leg: str | None = None,
    extra: list[str] | None = None,
) -> list[str]:
    """Render the `docker buildx build` command line: a push, or a local build into the Docker daemon.

    The push form's argument order reproduces bin/build-github exactly. Kept verbatim from it:

    - the whole cache-to string. `mode=max` keeps builder-stage layers, and
      `image-manifest=true,oci-mediatypes=true` is required for a plain
      `distribution` registry to accept the cache manifest — non-obvious, not
      guessable, and its absence makes the cache export fail outright.
    - the unconditional `--build-arg PACKAGE_VERSION=<tag>`, which every
      Dockerfile turns into its Sentry release identifier.
    - also tagging `:latest` when pushing a non-latest tag.

    A push also tags each of `mirrors` (`:tag` and `:latest`), so one buildx run
    publishes to every registry. The cache lives on `ref`, the primary, only.

    A local build reads the cache but never writes it: see "Images" in
    docs/guide/4-packages-and-builds.md for why.

    `leg` is the platform of one leg of a multi-platform image. It builds that
    platform, tags only `<ref>:<tag>-<os>-<arch>` and caches to
    `:buildcache-<os>-<arch>`: see "Multi-platform images" in
    docs/guide/4-packages-and-builds.md for why.

    `extra` is passed to buildx verbatim, just before the context.

    The build context is always the repo root. `code-path` in the old workflows
    was a *dockerfile prefix*, not a context — modelling it as a context breaks
    every build.
    """
    argv = ["docker", "buildx", "build"]
    cache_ref = f"{ref}:buildcache-{platform_suffix(leg)}" if leg else f"{ref}:buildcache"

    if not push:
        # Cross-build and load into the local daemon so docker compose can use the image.
        if spec.platform:
            argv += ["--platform", spec.platform]
        argv += ["--load"]
        if spec.cache:
            argv += ["--cache-from", f"type=registry,ref={cache_ref}"]
    else:
        if leg:
            # The tag names this platform, so make the builder build exactly it.
            argv += ["--platform", leg]
        if spec.cache:
            argv += [
                "--cache-from",
                f"type=registry,ref={cache_ref}",
                "--cache-to",
                f"type=registry,ref={cache_ref},mode=max,image-manifest=true,oci-mediatypes=true",
            ]

    for secret in secrets or []:
        argv += ["--secret", f"id={secret.id},env={secret.env}"]

    argv += ["--file", spec.dockerfile]
    if push and leg:
        argv += ["--tag", f"{ref}:{leg_tag(tag, leg)}"]
    else:
        for dest in [ref, *(mirrors or [])] if push else [ref]:
            argv += ["--tag", f"{dest}:{tag}"]
            if push and tag != "latest":
                argv += ["--tag", f"{dest}:latest"]

    if push:
        argv += ["--output", "type=registry"]

    argv += ["--build-arg", f"PACKAGE_VERSION={tag}"]
    for key in sorted(spec.args):
        argv += ["--build-arg", f"{key}={spec.args[key]}"]

    argv += extra or []
    argv.append(spec.context)
    return argv


@dataclass
class BuildStep:
    """What `image build` does with one bucket: `build` it, or `reuse` its published tag."""

    bucket: str
    tag: str
    action: Literal["build", "reuse"]


def plan_build(
    cfg: Config,
    bucket_names: list[str],
    head: str = "HEAD",
    *,
    force: bool = False,
    dirty: Collection[str] = (),
    is_published: Callable[[str, str], bool],
    tag: str | None = None,
) -> list[BuildStep]:
    """Decide, per bucket, whether to build it or reuse its published tag.

    A bucket is reused only when its tag is published, it is not in `dirty`,
    and `force` is off; `is_published(bucket, tag)` is not called otherwise.
    Every check that can raise runs before the caller pulls or builds anything.
    `tag` overrides the computed tag.
    """
    _check_known(cfg, bucket_names)

    steps: list[BuildStep] = []
    for name in bucket_names:
        step_tag = tag or sha_for_bucket(cfg, name, head)
        reuse = not force and name not in dirty and is_published(name, step_tag)
        steps.append(BuildStep(name, step_tag, "reuse" if reuse else "build"))

    configured = ", ".join(sorted(cfg.images)) or "(none)"
    for step in steps:
        if step.action == "build" and step.bucket not in cfg.images:
            raise ImageError(f"no `[image.{step.bucket}]` in config — not buildable here (configured: {configured})")
    return steps


def _check_known(cfg: Config, bucket_names: list[str]) -> None:
    known = buckets(cfg)
    for name in bucket_names:
        if name not in known:
            raise ImageError(f"unknown bucket: {name} (known: {', '.join(sorted(known)) or '(none)'})")


def parse_platforms(value: str) -> list[str]:
    """The `--platforms` list of `image merge`: at least two `os/arch[/variant]` entries."""
    platforms = list(dict.fromkeys(p.strip() for p in value.split(",") if p.strip()))
    for platform in platforms:
        parts = platform.split("/")
        if not 2 <= len(parts) <= 3 or not all(parts):
            raise ImageError(f"not a platform: {platform!r} (want os/arch[/variant], such as linux/arm64)")
    if len(platforms) < 2:
        raise ImageError("--platforms needs at least two platforms to merge, such as linux/amd64,linux/arm64")
    return platforms


@dataclass
class MergeStep:
    """What `image merge` does with one bucket.

    `merge` joins `sources` into the primary, then copies to every mirror.
    `copy` copies the complete primary to each of `lacking`. `skip` does nothing.
    """

    bucket: str
    tag: str
    refs: list[str]
    action: Literal["merge", "copy", "skip"]
    lacking: list[str]
    sources: list[str]


def plan_merge(
    cfg: Config,
    bucket_names: list[str],
    platforms: list[str],
    head: str = "HEAD",
    *,
    mirrors: bool = True,
    tag: str | None = None,
    platforms_at: Callable[[str, str], list[str] | None],
    leg_exists: Callable[[str, str, str], bool],
) -> list[MergeStep]:
    """Decide, per bucket, whether to join its legs, copy its published index, or skip it.

    `platforms_at(ref, tag)` lists what a published tag holds (None when it is
    not published). `leg_exists(ref, tag, platform)` probes one leg tag. A
    platform's source is its leg tag, else the final `:<tag>` when that already
    holds it: an image published before it was multi-platform. A platform with
    neither raises, for every bucket, before the caller pushes anything.
    """
    _check_known(cfg, bucket_names)
    steps: list[MergeStep] = []
    missing: list[str] = []
    for name in bucket_names:
        step_tag = tag or sha_for_bucket(cfg, name, head)
        refs = destination_refs(cfg, name, mirrors=mirrors)
        held = {ref: platforms_at(ref, step_tag) or [] for ref in refs}
        lacking = [ref for ref in refs if not all(has_platform(held[ref], p) for p in platforms)]
        primary = refs[0]
        if not lacking:
            steps.append(MergeStep(name, step_tag, refs, "skip", [], []))
            continue
        if primary not in lacking:
            steps.append(MergeStep(name, step_tag, refs, "copy", lacking, []))
            continue
        sources: list[str] = []
        for platform in platforms:
            if leg_exists(primary, step_tag, platform):
                sources.append(f"{primary}:{leg_tag(step_tag, platform)}")
            elif has_platform(held[primary], platform):
                sources.append(f"{primary}:{step_tag}")
            else:
                missing.append(f"{name} {platform}")
        steps.append(MergeStep(name, step_tag, refs, "merge", lacking, list(dict.fromkeys(sources))))
    if missing:
        raise ImageError(
            f"no leg tag or published image for: {', '.join(missing)}. Run `image build --leg` on that platform"
        )
    return steps


def is_not_found(stderr: str) -> bool:
    """Whether a failed `regctl manifest get` says the tag is absent.

    regctl exits 1 for every failure, so its message is the only signal. A
    missing tag reads `not found [http 404] ... manifest unknown`. Only those
    forms match, not a bare "not found", which other failures can contain.
    Anything else, such as `unauthorized` or a DNS failure, is an error, never
    a reason to rebuild.
    """
    text = stderr.lower()
    return any(form in text for form in ("[http 404]", "manifest unknown"))


def manifest_argv(ref: str, tag: str) -> list[str]:
    """The `regctl` fetch of a tag's top-level manifest, as JSON, to read its platforms.

    Its success also means the tag exists. No `--platform`: `regctl manifest
    get --platform` ignores the platform when the tag is a single manifest,
    not an index, and succeeds for any.
    """
    return ["regctl", "manifest", "get", "--format", "raw-body", f"{ref}:{tag}"]


def config_platform_argv(ref: str, tag: str) -> list[str]:
    """The `regctl` lookup of a single-manifest image's platform, from its config."""
    fmt = "{{.OS}}/{{.Architecture}}{{if .Variant}}/{{.Variant}}{{end}}"
    return ["regctl", "image", "config", "--format", fmt, f"{ref}:{tag}"]


def index_platforms(body: str) -> list[str] | None:
    """The platforms an index lists, or None when `body` is a single manifest.

    Attestation entries (`unknown/unknown`) are left out.
    """
    try:
        manifest = json.loads(body)
    except ValueError as e:
        raise ImageError(f"registry returned a manifest that is not JSON: {e}") from e
    if "manifests" not in manifest:
        return None
    found: list[str] = []
    for entry in manifest["manifests"]:
        p = entry.get("platform") or {}
        if p.get("os", "unknown") == "unknown":
            continue
        found.append("/".join(x for x in (p.get("os"), p.get("architecture"), p.get("variant")) if x))
    return found


def has_platform(platforms: Collection[str], want: str) -> bool:
    """Whether `want` (`os/arch[/variant]`) is among `platforms`.

    A variant is compared only when both sides name one, so `linux/arm64`
    matches the `linux/arm64/v8` an arm64 image's config reports.
    """
    w = want.split("/")
    for have in platforms:
        h = have.split("/")
        if h[:2] == w[:2] and (len(h) < 3 or len(w) < 3 or h[2] == w[2]):
            return True
    return False


def host_platform(machine: str) -> str:
    """The `linux/<arch>` platform of a host whose CPU `platform.machine()` names.

    Python reports `x86_64` and `aarch64`; Docker names them `amd64` and `arm64`.
    """
    arch = machine.lower()
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)
    return f"linux/{arch}"


def native_platform_argv() -> list[str]:
    """The Docker daemon's own platform, such as `linux/arm64` on an arm64 runner."""
    return ["docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}"]


def merge_argv(sources: list[str], targets: list[str]) -> list[str]:
    """Join images into one index under each of `targets`, keeping their attestations."""
    argv = ["docker", "buildx", "imagetools", "create"]
    for target in targets:
        argv += ["--tag", target]
    return argv + sources


def digest_argv(ref: str, tag: str) -> list[str]:
    """The `regctl` lookup of a tag's top-level manifest digest.

    No `--platform`: for a multi-platform image this is
    the index digest, so the kubelet still picks its own platform.
    """
    return ["regctl", "image", "digest", f"{ref}:{tag}"]


def copy_argv(src: str, dst: str) -> list[str]:
    """The `regctl` copy of a published image (every platform) to another registry."""
    return ["regctl", "image", "copy", src, dst]


def render_compose(cfg: Config, template: str, head: str = "HEAD") -> str:
    """Substitute `[[bucket]]` placeholders with fully-qualified image refs.

    Unmatched `[[foo]]` is left as-is, and `${VAR}` is left for docker-compose
    to expand. A bucket with no placeholder is simply a no-op replace.
    """
    out = template
    for bucket in sorted(buckets(cfg)):
        version = sha_for_bucket(cfg, bucket, head)
        out = out.replace(f"[[{bucket}]]", f"{image_ref(cfg, bucket)}:{version}")
    return out
