"""`tangier.registry`: what a registry's answers mean, over a fake runner."""

import unittest

from tangier import registry
from tangier.image import ImageError
from tangier.runner import Result
from tangier.tests.image.test_image import AMD, PRIMARY, TAG, _final, _registry
from tangier.tests.support import UNAUTHORIZED, RecordingRunner


class TestPlatformsAt(unittest.TestCase):
    def test_a_single_manifest_reports_its_config_platform(self) -> None:
        # `regctl manifest get --platform linux/arm64` succeeds on an amd64-only
        # single manifest, so the platform comes from the image config instead.
        runner = RecordingRunner(
            {
                _final(PRIMARY): Result(0, '{"mediaType": "application/vnd.oci.image.manifest.v1+json"}'),
                ("regctl", "image", "config"): Result(0, "linux/amd64\n"),
            }
        )
        self.assertEqual(registry.platforms_at(runner, PRIMARY, TAG), [AMD])

    def test_a_missing_tag_has_no_platforms(self) -> None:
        self.assertIsNone(registry.platforms_at(_registry(), PRIMARY, TAG))

    def test_a_registry_error_is_not_a_missing_tag(self) -> None:
        runner = _registry(extra={("regctl", "manifest", "get"): UNAUTHORIZED})
        with self.assertRaises(ImageError) as ctx:
            _ = registry.platforms_at(runner, PRIMARY, TAG)
        self.assertIn("unauthorized", str(ctx.exception))
