"""Ask a registry what is published: whether a tag exists, and for which platforms.

Each question runs `regctl` through a `Runner`. `tangier.image` builds the
command lines and parses the answers.
"""

from __future__ import annotations

from tangier.config import Config
from tangier.image import (
    ImageError,
    config_platform_argv,
    has_platform,
    image_ref,
    index_platforms,
    is_not_found,
    manifest_argv,
)
from tangier.runner import Runner


def tag_published(config: Config, runner: Runner, bucket: str, tag: str) -> bool:
    """Whether the primary registry has `bucket`'s image at `tag`.

    With the spec's `platform` set, the tag must hold that platform; without
    it, the tag need only exist. Mirrors are not probed. Raises `ImageError`
    on any answer but "not found", as `tag_exists` does.
    """
    ref = image_ref(config, bucket)
    spec = config.images.get(bucket)
    if spec and spec.platform:
        found = platforms_at(runner, ref, tag)
        return found is not None and has_platform(found, spec.platform)
    return tag_exists(runner, ref, tag)


def tag_exists(runner: Runner, ref: str, tag: str) -> bool:
    """Whether `<ref>:<tag>` is already in its registry, whatever platforms it holds.

    Only a "not found" answer means unpublished. A missing `regctl`, or a check
    that fails for any other reason (auth, network), raises: reporting "missing"
    would rebuild and re-push a published tag.
    """
    _need_regctl(runner)
    result = runner.run(manifest_argv(ref, tag))
    if result.ok:
        return True
    _raise_unless_not_found(result.stderr, f"whether {ref}:{tag} is published")
    return False


def platforms_at(runner: Runner, ref: str, tag: str) -> list[str] | None:
    """The platforms `<ref>:<tag>` holds, or None when the tag is not published.

    Reads the index's platform list, or a single manifest's config.
    """
    _need_regctl(runner)
    result = runner.run(manifest_argv(ref, tag))
    if not result.ok:
        _raise_unless_not_found(result.stderr, f"which platforms {ref}:{tag} holds")
        return None
    found = index_platforms(result.stdout)
    if found is not None:
        return found
    config = runner.run(config_platform_argv(ref, tag))
    if not config.ok:
        raise ImageError(f"cannot read the platform of {ref}:{tag}: {config.stderr.strip()}")
    return [config.stdout.strip()]


def _raise_unless_not_found(stderr: str, what: str) -> None:
    if not is_not_found(stderr):
        raise ImageError(f"cannot check {what}: {stderr.strip() or 'regctl failed with no message'}")


def _need_regctl(runner: Runner) -> None:
    if runner.which("regctl") is None:
        raise ImageError("regctl not found on PATH — cannot check whether the tag is published")
