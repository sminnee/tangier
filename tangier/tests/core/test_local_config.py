"""`<stem>.local.toml` merged over the config, through `cli.main`.

Each test writes the config and its local file into a temporary directory.
"""

import contextlib
import io
import os
import tempfile
import unittest

from tangier.config import DeployEnv, read_config_with_local
from tangier.tests.support import RecordingRunner, run_cli

ROLE = "arn:aws:iam::1:role/ci/deploy-uat"
BASE = f"""
[api]
paths = ["api/**"]
sha = true

[registry]
url = "registry.example/ns"
mirrors = ["mirror.example/ns"]

[deploy]
connect = "aws-ssm"

[deploy.uat]
namespace = "u"
overlay = "o"

[deploy.uat.vars]
HOST = "uat.example"
TIER = "small"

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

[gate.test]
cmd = "true"
scope = ["api"]
"""


class LocalConfigCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.config = self.write("pipeline.toml", BASE)
        self.local = os.path.join(self.dir, "pipeline.local.toml")

    def write(self, name: str, body: str) -> str:
        path = os.path.join(self.dir, name)
        with open(path, "w") as fh:
            _ = fh.write(body)
        return path

    def write_local(self, body: str) -> None:
        _ = self.write("pipeline.local.toml", body)

    def run_cli(self, *argv: str, config: str | None = None) -> tuple[int, str, str]:
        return run_cli("--config", config or self.config, *argv, runner=RecordingRunner())


class TestMerge(LocalConfigCase):
    def test_a_registry_url_replaces_the_url_and_keeps_the_mirrors(self) -> None:
        self.write_local('[registry]\nurl = "other.example/ns"\n')
        code, out, _ = self.run_cli("image", "registries")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["other.example/ns", "mirror.example/ns"])

    def test_an_empty_mirrors_list_clears_the_mirrors(self) -> None:
        self.write_local("[registry]\nmirrors = []\n")
        code, out, _ = self.run_cli("image", "registries")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["registry.example/ns"])

    def test_a_new_deploy_env_is_added(self) -> None:
        self.write_local('[deploy.dev]\nnamespace = "d"\noverlay = "od"\nconnect = "tailnet"\n')
        code, out, _ = self.run_cli("connect", "show", "dev")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["connect=tailnet"])

    def test_an_existing_deploy_env_keeps_the_keys_it_does_not_name(self) -> None:
        self.write_local('[deploy.uat]\nnamespace = "mine"\n\n[deploy.uat.vars]\nHOST = "me.example"\n')
        with contextlib.redirect_stderr(io.StringIO()):
            config, _ = read_config_with_local(self.config)
        self.assertEqual(
            config.deploy.envs["uat"],
            DeployEnv(
                name="uat",
                namespace="mine",
                overlay="o",
                vars={"HOST": "me.example", "TIER": "small"},
                connect="aws-ssm",
            ),
        )

    def test_an_aws_ssm_env_key_is_replaced(self) -> None:
        other = "arn:aws:iam::2:role/ci/deploy-uat"
        self.write_local(f'[aws-ssm.uat]\nrole = "{other}"\n')
        code, out, _ = self.run_cli("connect", "show", "uat")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["connect=aws-ssm", f"aws-role={other}", "aws-region=ap-southeast-6"])


class TestNotice(LocalConfigCase):
    def test_the_notice_names_the_local_file_once(self) -> None:
        self.write_local('[registry]\nurl = "other.example/ns"\n')
        _, _, err = self.run_cli("image", "registries")
        self.assertEqual(err, f"tangier: applying local overrides from {self.local}\n")

    def test_no_local_file_prints_no_notice(self) -> None:
        code, out, err = self.run_cli("image", "registries")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["registry.example/ns", "mirror.example/ns"])
        self.assertNotIn("local overrides", err)

    def test_another_config_reads_its_own_local_file(self) -> None:
        other = self.write("x.toml", BASE)
        self.write_local('[registry]\nurl = "pipeline-local.example/ns"\n')
        _ = self.write("x.local.toml", '[registry]\nurl = "x-local.example/ns"\n')
        code, out, err = self.run_cli("image", "registries", config=other)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], "x-local.example/ns")
        self.assertIn(os.path.join(self.dir, "x.local.toml"), err)


class TestRejected(LocalConfigCase):
    def assert_rejected(self, body: str, fragment: str) -> None:
        self.write_local(body)
        code, out, err = self.run_cli("image", "registries")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn(f"config error: {self.local}: ", err)
        self.assertIn(fragment, err)

    def test_a_gate_table(self) -> None:
        self.assert_rejected('[gate.test]\ncmd = "false"\n', "`[gate]`")

    def test_an_unknown_registry_key(self) -> None:
        self.assert_rejected('[registry]\nother = "x"\n', "`other`")

    def test_a_deploy_scalar(self) -> None:
        self.assert_rejected('[deploy]\nconnect = "tailnet"\n', "`[deploy].connect`")

    def test_deploy_rollout(self) -> None:
        self.assert_rejected("[deploy.rollout]\nmax_wait = 5\n", "`[deploy.rollout]`")

    def test_deploy_after(self) -> None:
        self.assert_rejected('[deploy.after]\ncmd = "true"\n', "`[deploy.after]`")

    def test_an_aws_ssm_scalar(self) -> None:
        self.assert_rejected('[aws-ssm]\nregion = "us-east-1"\n', "`[aws-ssm].region`")

    def test_malformed_toml(self) -> None:
        self.assert_rejected("[registry\n", "Expected")

    def test_a_merged_check_names_both_files(self) -> None:
        self.write_local('[deploy.dev]\nnamespace = "d"\n')
        code, _, err = self.run_cli("image", "registries")
        self.assertEqual(code, 2)
        self.assertIn(f"{self.config} + {self.local}: `[deploy.dev]` requires `overlay`", err)


class TestGroups(LocalConfigCase):
    """A malformed local file fails each group that reads it, and changes nothing for the rest."""

    def test_image_deploy_and_connect_read_it(self) -> None:
        self.write_local("[registry\n")
        for argv in (("image", "registries"), ("deploy", "--versions", "uat"), ("connect", "show", "uat")):
            with self.subTest(argv=argv):
                code, _, err = self.run_cli(*argv)
                self.assertEqual(code, 2)
                self.assertIn(f"config error: {self.local}: ", err)

    def test_changemap_gate_and_tailnet_never_read_it(self) -> None:
        argvs = (("changemap", "list"), ("gate", "list"), ("tailnet", "check", "uat"))
        without = [self.run_cli(*argv) for argv in argvs]
        self.write_local("[registry\n")
        for argv, expected in zip(argvs, without, strict=True):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_cli(*argv), expected)


if __name__ == "__main__":
    unittest.main()
