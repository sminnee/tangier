"""Config parser tests.

The `TestTomlReader` / `TestConfigWarnings` cases are ported from askastro's
`bin/changemap_test.py` unchanged in substance — they pin the tag grammar that
SHA parity depends on. The reserved-section cases are new.
"""

import unittest

from tangier.config import (
    DEFAULT_SHA_EXCLUDE,
    AwsSsmEnv,
    ConfigError,
    GateSet,
    GateSpec,
    TailnetEnv,
    Workload,
    digest_var_for,
    gate_groups,
    read_config,
    scope_tags,
)
from tangier.tests.support import parse_toml, parse_toml_stderr


def assert_config_error(test: unittest.TestCase, body: str, *fragments: str) -> None:
    """Parsing `body` raises a ConfigError whose message holds each fragment."""
    with test.assertRaises(ConfigError) as ctx:
        _ = parse_toml(body)
    for fragment in fragments:
        test.assertIn(fragment, str(ctx.exception))


class TestTomlReader(unittest.TestCase):
    # SPEC: changemap#toml-table-form
    # SPEC: changemap#items-field-projection
    # SPEC: changemap#sha-bucket-walk
    # SPEC: changemap#touched-opt-in
    # SPEC: changemap#subsystem-depends-key
    # SPEC: changemap#str-or-list-shorthand
    def test_parses_all_fields(self) -> None:
        cfg = parse_toml(
            "\n".join(
                [
                    "[a]",
                    'paths = "a/**"',
                    "sha = true",
                    "touched = true",
                    "[b]",
                    'paths = ["b/**"]',
                    'depends = "a"',
                    'sha = "a"',
                    'unittest_items = "py/b"',
                    'e2e_items = ["e/b1", "e/b2"]',
                ]
            )
        )
        self.assertEqual(cfg.paths, {"a": ["a/**"], "b": ["b/**"]})
        self.assertEqual(cfg.sha_bucket, {"a": "a", "b": "a"})
        self.assertEqual(cfg.touched, {"a"})
        self.assertEqual(cfg.depends, {"b": ["a"]})
        self.assertEqual(cfg.items, {"unittest": {"b": ["py/b"]}, "e2e": {"b": ["e/b1", "e/b2"]}})

    # SPEC: changemap#exclude-subtracts-from-paths
    # SPEC: changemap#str-or-list-shorthand
    def test_parses_exclude_field(self) -> None:
        cfg = parse_toml(
            "\n".join(
                [
                    "[a]",
                    'paths = "a/**"',
                    "sha = true",
                    'exclude = "a/gen.ts"',
                    "[b]",
                    'paths = "b/**"',
                    "sha = true",
                    'exclude = ["b/one.ts", "b/two.ts"]',
                ]
            )
        )
        # Bare string and list both normalise to a list; tags without the field are absent.
        self.assertEqual(cfg.exclude, {"a": ["a/gen.ts"], "b": ["b/one.ts", "b/two.ts"]})

    # SPEC: changemap#file-set-field
    def test_exclude_on_files_table_raises(self) -> None:
        # A file-set table's globs are already an explicit allowlist — nothing to subtract from.
        assert_config_error(self, '[unittest-files]\nfiles = true\npaths = ["a/**"]\nexclude = "a/gen.py"\n', "exclude")

    # SPEC: changemap#file-set-field
    def test_tag_fields_on_files_table_raise(self) -> None:
        # A file-set is never selected, so each of these would be silently ignored.
        for field in ("sha = true", "touched = true", 'depends = "a"', 'unittest_items = "a"'):
            with self.subTest(field=field):
                assert_config_error(
                    self,
                    f'[a]\npaths = "a/**"\nsha = true\n[unittest-files]\nfiles = true\n{field}\n',
                    field.split(" ")[0],
                )

    # SPEC: changemap#unknown-field-raises
    def test_unknown_field_raises(self) -> None:
        assert_config_error(self, '[a]\npaths = "a/**"\nfoo = "bar"\n', "foo")

    # SPEC: changemap#unknown-dependency-raises
    def test_unknown_dependency_raises(self) -> None:
        assert_config_error(self, '[a]\npaths = "a/**"\ndepends = "nonexistent"\n', "nonexistent")

    # SPEC: changemap#cycle-raises
    def test_cycle_raises(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _ = parse_toml('[a]\npaths = "a/**"\ndepends = "b"\n[b]\npaths = "b/**"\ndepends = "a"\n')
        self.assertIn("cycle", str(ctx.exception).lower())

    def test_paths_optional_for_aggregator_tags(self) -> None:
        cfg = parse_toml('[a]\npaths = "a/**"\n[agg]\ndepends = "a"\ntouched = true\n')
        self.assertEqual(cfg.paths["agg"], [])
        self.assertEqual(cfg.depends["agg"], ["a"])

    # SPEC: changemap#file-set-field
    def test_files_table_registered_as_projection_only(self) -> None:
        cfg = parse_toml(
            "\n".join(
                [
                    "[a]",
                    'paths = "a/**"',
                    "sha = true",
                    "[unittest-files]",
                    "files = true",
                    'paths = ["a/**/*_test.py"]',
                ]
            )
        )
        self.assertEqual(cfg.file_sets, {"unittest-files": ["a/**/*_test.py"]})
        # Projection-only: never enters the tag-match map.
        self.assertNotIn("unittest-files", cfg.paths)

    # SPEC: changemap#file-set-field
    def test_files_table_must_be_true(self) -> None:
        assert_config_error(self, '[x]\nfiles = "yes"\npaths = ["a/**"]\n', "files")

    def test_non_table_top_level_raises(self) -> None:
        assert_config_error(self, 'a = "not a table"\n', "must be a table")


class TestConfigWarnings(unittest.TestCase):
    # SPEC: changemap#warn-tag-without-input
    def test_warns_when_tag_has_no_paths_and_no_depends(self) -> None:
        stderr = parse_toml_stderr("[empty]\ntouched = true\n")
        self.assertIn("empty", stderr)
        self.assertIn("neither", stderr)

    # SPEC: changemap#warn-tag-without-output
    def test_warns_when_tag_has_no_outputs(self) -> None:
        stderr = parse_toml_stderr('[lonely]\npaths = "x/**"\n')
        self.assertIn("lonely", stderr)
        self.assertIn("no sha", stderr)


class TestNestedTags(unittest.TestCase):
    # SPEC: changemap#tags-table-nesting
    def test_tags_table_declares_tags(self) -> None:
        cfg = parse_toml('[tags.a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.paths, {"a": ["a/**"]})
        self.assertEqual(cfg.sha_bucket, {"a": "a"})

    def test_bare_and_nested_tags_mix(self) -> None:
        cfg = parse_toml('[a]\npaths = "a/**"\nsha = true\n[tags.b]\npaths = "b/**"\nsha = true\n')
        self.assertEqual(set(cfg.paths), {"a", "b"})

    def test_depends_resolves_across_the_bare_nested_boundary(self) -> None:
        # Dependency validation is post-parse, so a nested tag may depend on a
        # bare one declared later in the file (and vice versa).
        cfg = parse_toml('[tags.b]\npaths = "b/**"\ndepends = "a"\nsha = true\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.depends["b"], ["a"])

    def test_duplicate_tag_in_both_forms_raises(self) -> None:
        assert_config_error(self, '[a]\npaths = "a/**"\n[tags.a]\npaths = "other/**"\n', "both")

    def test_reserved_name_usable_as_a_tag_when_nested(self) -> None:
        # `[sha]` is the reserved settings section; a tag genuinely called `sha`
        # is written `[tags.sha]` and the two coexist.
        cfg = parse_toml('[sha]\nexclude = []\n[tags.sha]\npaths = "s/**"\nsha = true\n')
        self.assertEqual(cfg.paths["sha"], ["s/**"])
        self.assertEqual(cfg.sha.exclude, [])

    def test_malformed_reserved_section_error_names_the_nesting_escape(self) -> None:
        assert_config_error(self, 'sha = "not a table"\n', "[tags.sha]")


class TestShaSettings(unittest.TestCase):
    # SPEC: changemap#sha-exclude
    def test_default_excludes_readmes(self) -> None:
        cfg = parse_toml('[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.sha.exclude, DEFAULT_SHA_EXCLUDE)

    def test_explicit_empty_exclude_disables_filtering(self) -> None:
        # An explicit `exclude = []` must stay distinguishable from an absent
        # section, which gets the default.
        cfg = parse_toml('[sha]\nexclude = []\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.sha.exclude, [])

    def test_custom_exclude_replaces_the_default(self) -> None:
        cfg = parse_toml('[sha]\nexclude = ["**/*.md", "docs/**"]\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.sha.exclude, ["**/*.md", "docs/**"])

    def test_string_shorthand_normalises_to_list(self) -> None:
        cfg = parse_toml('[sha]\nexclude = "**/*.md"\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.sha.exclude, ["**/*.md"])

    def test_unknown_key_raises(self) -> None:
        assert_config_error(self, '[sha]\nnope = 1\n[a]\npaths = "a/**"\nsha = true\n', "nope")


class TestRunners(unittest.TestCase):
    # SPEC: changemap#runners-section
    def test_parses_runners(self) -> None:
        cfg = parse_toml(
            "\n".join(
                [
                    "[runners]",
                    'unittest = { cmd = "bin/test", files = "unittest-files" }',
                    'e2e = { cmd = "bin/e2e-test" }',
                    "[unittest-files]",
                    "files = true",
                    'paths = ["a/**/*_test.py"]',
                    "[a]",
                    'paths = "a/**"',
                    "sha = true",
                ]
            )
        )
        self.assertEqual(cfg.runners["unittest"].cmd, "bin/test")
        self.assertEqual(cfg.runners["unittest"].files, "unittest-files")
        # A runner with no `files` never gets a --files suffix.
        self.assertIsNone(cfg.runners["e2e"].files)

    def test_runner_requires_cmd(self) -> None:
        assert_config_error(self, '[runners]\nunittest = { files = "x" }\n[a]\npaths = "a/**"\nsha = true\n', "cmd")

    def test_runner_rejects_unknown_key(self) -> None:
        assert_config_error(
            self, '[runners]\nunittest = { cmd = "x", nope = "y" }\n[a]\npaths = "a/**"\nsha = true\n', "nope"
        )


class TestRegistryAndImage(unittest.TestCase):
    def test_parses_registry_url_and_strips_trailing_slash(self) -> None:
        cfg = parse_toml('[registry]\nurl = "reg.example/ns/"\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.registry, "reg.example/ns")

    def _mirrors(self, mirrors: str):
        return parse_toml(f'[registry]\nurl = "reg.example/ns"\nmirrors = {mirrors}\n[a]\npaths = "a/**"\nsha = true\n')

    def test_parses_mirrors_and_strips_trailing_slashes(self) -> None:
        cfg = self._mirrors('["a.example/ns/", "b.example/ns"]')
        self.assertEqual(cfg.registry_mirrors, ["a.example/ns", "b.example/ns"])

    def test_mirrors_default_to_none(self) -> None:
        cfg = parse_toml('[registry]\nurl = "reg.example/ns"\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.registry_mirrors, [])

    def test_rejects_a_mirror_equal_to_url(self) -> None:
        with self.assertRaisesRegex(ConfigError, "repeats `url`"):
            _ = self._mirrors('["reg.example/ns/"]')

    def test_rejects_a_duplicate_mirror(self) -> None:
        with self.assertRaisesRegex(ConfigError, "twice"):
            _ = self._mirrors('["m.example/ns", "m.example/ns"]')

    def test_rejects_an_empty_mirror(self) -> None:
        with self.assertRaisesRegex(ConfigError, "empty"):
            _ = self._mirrors('["/"]')

    def test_rejects_mirrors_that_are_not_a_list(self) -> None:
        with self.assertRaisesRegex(ConfigError, "list of strings"):
            _ = self._mirrors('"m.example/ns"')

    def test_parses_image_defaults(self) -> None:
        cfg = parse_toml('[image.a]\ndockerfile = "a/Dockerfile"\n[a]\npaths = "a/**"\nsha = true\n')
        spec = cfg.images["a"]
        self.assertEqual(spec.dockerfile, "a/Dockerfile")
        self.assertEqual(spec.context, ".")
        self.assertTrue(spec.cache)
        self.assertEqual(spec.secrets, [])

    def test_image_requires_dockerfile(self) -> None:
        assert_config_error(self, '[image.a]\ncontext = "."\n[a]\npaths = "a/**"\nsha = true\n', "dockerfile")

    def test_image_for_unknown_bucket_raises(self) -> None:
        assert_config_error(self, '[image.nope]\ndockerfile = "d"\n[a]\npaths = "a/**"\nsha = true\n', "nope")


class TestK8sAndDeploy(unittest.TestCase):
    def test_deployments_default_to_the_bucket_name(self) -> None:
        cfg = parse_toml('[k8s.a]\ncontainer = "worker"\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.k8s["a"].deployments, ["a"])
        self.assertEqual(cfg.k8s["a"].statefulsets, [])
        self.assertEqual(cfg.k8s["a"].container, "worker")

    def test_version_var_is_derived_from_the_bucket_name(self) -> None:
        cfg = parse_toml('[k8s.my-svc]\ndeployments = ["x"]\n[my-svc]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.k8s["my-svc"].version_var, "MY_SVC_VERSION")

    def test_one_bucket_can_drive_several_deployments(self) -> None:
        cfg = parse_toml('[k8s.a]\ndeployments = ["a", "a-worker"]\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.k8s["a"].deployments, ["a", "a-worker"])

    def test_statefulsets_parse_from_a_list(self) -> None:
        cfg = parse_toml('[k8s.a]\nstatefulsets = ["a-db", "a-cache"]\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.k8s["a"].statefulsets, ["a-db", "a-cache"])

    def test_statefulsets_alone_back_no_deployment(self) -> None:
        cfg = parse_toml('[k8s.a]\nstatefulsets = ["a-db"]\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.k8s["a"].deployments, [])
        self.assertEqual(cfg.k8s["a"].live_workload(), Workload("StatefulSet", "a-db"))

    def test_a_bucket_can_back_both_kinds(self) -> None:
        cfg = parse_toml('[k8s.a]\ndeployments = ["a"]\nstatefulsets = ["a-db"]\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual((cfg.k8s["a"].deployments, cfg.k8s["a"].statefulsets), (["a"], ["a-db"]))
        self.assertEqual(cfg.k8s["a"].live_workload(), Workload("Deployment", "a"))

    def test_k8s_for_unknown_bucket_raises(self) -> None:
        # A typo here would otherwise be silent deploy breakage: the version
        # variable it derives would never be substituted into any manifest.
        assert_config_error(self, '[k8s.nope]\ndeployments = ["x"]\n[a]\npaths = "a/**"\nsha = true\n', "nope")

    def test_parses_deploy_envs_and_rollout(self) -> None:
        cfg = parse_toml(
            "\n".join(
                [
                    "[deploy.uat]",
                    'namespace = "ns-uat"',
                    'overlay = "k8s/overlays/uat"',
                    "migration_timeout = 600",
                    'migration_job = "mig-${A_VERSION}"',
                    'migration_version_bucket = "a"',
                    "[deploy.rollout]",
                    "max_wait = 900",
                    "crash_threshold = 5",
                    "stuck_grace = 90",
                    "[a]",
                    'paths = "a/**"',
                    "sha = true",
                ]
            )
        )
        env = cfg.deploy.envs["uat"]
        self.assertEqual(env.namespace, "ns-uat")
        self.assertEqual(env.migration_version_bucket, "a")
        self.assertEqual(cfg.deploy.rollout.max_wait, 900)
        self.assertEqual(cfg.deploy.rollout.crash_threshold, 5)
        self.assertEqual(cfg.deploy.rollout.stuck_grace, 90)
        # Unset rollout keys keep their defaults.
        self.assertEqual(cfg.deploy.rollout.poll_interval, 10)
        # `rollout` is not an environment.
        self.assertNotIn("rollout", cfg.deploy.envs)

    def test_stuck_grace_defaults_and_must_be_an_int(self) -> None:
        cfg = parse_toml('[deploy.rollout]\nmax_wait = 900\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.deploy.rollout.stuck_grace, 60)
        assert_config_error(
            self, '[deploy.rollout]\nstuck_grace = "1m"\n[a]\npaths = "a/**"\nsha = true\n', "stuck_grace"
        )

    def test_deploy_env_requires_namespace_and_overlay(self) -> None:
        assert_config_error(self, '[deploy.uat]\nnamespace = "ns"\n[a]\npaths = "a/**"\nsha = true\n', "overlay")


class TestReadConfigErrors(unittest.TestCase):
    def test_missing_file_raises_filenotfound(self) -> None:
        with self.assertRaises(FileNotFoundError):
            _ = read_config("/nonexistent/pipeline.toml")


if __name__ == "__main__":
    _ = unittest.main()


class TestRunnerFilesValidation(unittest.TestCase):
    # A typo here is otherwise silent: explain drops the --files suffix and CI
    # goes green having tested the wrong thing.
    def test_runner_files_naming_no_file_set_raises(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            _ = parse_toml(
                "\n".join(
                    [
                        "[runners]",
                        'unittest = { cmd = "bin/test", files = "unittest-fils" }',
                        "[unittest-files]",
                        "files = true",
                        'paths = ["a/**/*_test.py"]',
                        "[a]",
                        'paths = "a/**"',
                        "sha = true",
                    ]
                )
            )
        self.assertIn("unittest-fils", str(ctx.exception))

    def test_runner_without_files_is_fine(self) -> None:
        cfg = parse_toml('[runners]\ne2e = { cmd = "bin/e2e-test" }\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertIsNone(cfg.runners["e2e"].files)


class TestShaGlobWarning(unittest.TestCase):
    # `git ls-tree` takes literal prefixes, not globs, so a starred path
    # contributes nothing to the hash and the image stops rebuilding.
    def test_warns_when_a_sha_bucket_tag_uses_a_star_glob(self) -> None:
        stderr = parse_toml_stderr('[a]\npaths = "src/*.py"\nsha = true\n')
        self.assertIn("src/*.py", stderr)
        self.assertIn("contributes nothing", stderr)

    def test_no_warning_for_literal_or_dir_star_star_paths(self) -> None:
        stderr = parse_toml_stderr('[a]\npaths = ["src/**", "Makefile"]\nsha = true\n')
        self.assertNotIn("contributes nothing", stderr)

    def test_warns_for_a_dependency_that_feeds_a_bucket(self) -> None:
        stderr = parse_toml_stderr('[lib]\npaths = "lib/*.py"\n[a]\npaths = "a/**"\ndepends = "lib"\nsha = true\n')
        self.assertIn("lib/*.py", stderr)

    def test_no_warning_for_a_tag_outside_every_bucket(self) -> None:
        # Tag matching uses the full glob engine, so a starred path is only a
        # problem when it feeds a content hash.
        stderr = parse_toml_stderr('[docs]\npaths = "**/*.md"\ntouched = true\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertNotIn("contributes nothing", stderr)


class TestAfterHook(unittest.TestCase):
    def test_string_shorthand_splits_and_defaults_to_non_fatal(self) -> None:
        cfg = parse_toml('[deploy]\nafter = "bin/sentry-release ${ENV}"\n')
        self.assertEqual(cfg.deploy.after.argv, ["bin/sentry-release", "${ENV}"])
        self.assertFalse(cfg.deploy.after.fatal)

    def test_explicit_table_form(self) -> None:
        cfg = parse_toml('[deploy.after]\ncmd = "bin/x"\nfatal = true\n')
        self.assertEqual(cfg.deploy.after.argv, ["bin/x"])
        self.assertTrue(cfg.deploy.after.fatal)

    def test_absent_means_no_hook(self) -> None:
        self.assertIsNone(parse_toml('[a]\npaths = "a/**"\n').deploy.after)

    def test_quoted_argument_survives_splitting(self) -> None:
        cfg = parse_toml("[deploy]\nafter = \"bin/notify 'a b'\"\n")
        self.assertEqual(cfg.deploy.after.argv, ["bin/notify", "a b"])

    def test_the_string_form_is_not_reported_as_a_malformed_table(self) -> None:
        # `_require_table` would say "`[deploy.after]` ... must be a table, got
        # str", which is both wrong and unactionable. Parsing `after` first is
        # what prevents that.
        cfg = parse_toml('[deploy]\nafter = "bin/x"\n')
        self.assertEqual(cfg.deploy.after.argv, ["bin/x"])

    def test_shell_operator_is_rejected_at_parse_time(self) -> None:
        for op in ("&&", "||", "|", ";", ">", "&"):
            with self.subTest(op=op):
                assert_config_error(self, f'[deploy]\nafter = "bin/x {op} bin/y"\n', "without a shell", "script")

    def test_command_substitution_is_rejected(self) -> None:
        # Neither form can ever be substituted, so both mean "run a shell".
        for marker in ("$(whoami)", "`whoami`"):
            with self.subTest(marker=marker):
                assert_config_error(self, f'[deploy]\nafter = "bin/x {marker}"\n')

    def test_an_operator_inside_an_argument_is_not_a_shell_operator(self) -> None:
        # `&` here is a character in a value, not a backgrounding operator. No
        # shell ever sees it, so rejecting it would refuse a legitimate hook.
        cfg = parse_toml('[deploy]\nafter = "bin/notify --to=a&b"\n')
        self.assertEqual(cfg.deploy.after.argv, ["bin/notify", "--to=a&b"])

    def test_the_substitution_syntax_is_not_an_operator(self) -> None:
        cfg = parse_toml('[deploy]\nafter = "bin/x ${ENV}"\n')
        self.assertEqual(cfg.deploy.after.argv, ["bin/x", "${ENV}"])

    def test_empty_command_is_rejected(self) -> None:
        assert_config_error(self, '[deploy]\nafter = ""\n')

    def test_table_without_cmd_is_rejected(self) -> None:
        assert_config_error(self, "[deploy.after]\nfatal = true\n", "requires `cmd`")

    def test_after_does_not_become_a_deploy_environment(self) -> None:
        cfg = parse_toml('[deploy]\nafter = "bin/x"\n[deploy.uat]\nnamespace = "ns"\noverlay = "k8s/uat"\n')
        self.assertEqual(sorted(cfg.deploy.envs), ["uat"])


REGISTRY = '[registry]\nurl = "registry.example/ns"\n'


class TestDeployDigests(unittest.TestCase):
    def test_off_by_default(self) -> None:
        self.assertFalse(parse_toml('[deploy.uat]\nnamespace = "n"\noverlay = "o"\n').deploy.digests)

    def test_true_turns_it_on(self) -> None:
        self.assertTrue(parse_toml(f"{REGISTRY}[deploy]\ndigests = true\n").deploy.digests)

    def test_needs_a_registry(self) -> None:
        assert_config_error(self, "[deploy]\ndigests = true\n", "[registry] url")

    def test_a_non_boolean_is_rejected(self) -> None:
        assert_config_error(self, '[deploy]\ndigests = "yes"\n', "digests")

    def test_digests_is_not_read_as_an_environment(self) -> None:
        cfg = parse_toml(f'{REGISTRY}[deploy]\ndigests = true\n[deploy.uat]\nnamespace = "n"\noverlay = "o"\n')
        self.assertEqual(list(cfg.deploy.envs), ["uat"])

    def test_digest_var_follows_the_version_var_name_rule(self) -> None:
        self.assertEqual(digest_var_for("astronort-lector"), "ASTRONORT_LECTOR_DIGEST")


UAT = '[deploy.uat]\nnamespace = "n"\noverlay = "o"\n'


class TestDeployVars(unittest.TestCase):
    def test_vars_parse_and_an_empty_string_is_a_value(self) -> None:
        cfg = parse_toml(f'{UAT}vars = {{ APP_HOST = "uat2.example", CDN_HOST = "" }}\n')
        self.assertEqual(cfg.deploy.envs["uat"].vars, {"APP_HOST": "uat2.example", "CDN_HOST": ""})

    def test_absent_vars_are_empty(self) -> None:
        self.assertEqual(parse_toml(UAT).deploy.envs["uat"].vars, {})

    def test_a_non_string_value_is_rejected(self) -> None:
        assert_config_error(self, f"{UAT}vars = {{ PORT = 80 }}\n", "`[deploy.uat].vars` must be a table of strings")

    def test_a_non_table_is_rejected(self) -> None:
        assert_config_error(self, f'{UAT}vars = "APP_HOST=x"\n', "`[deploy.uat].vars` must be a table of strings")

    def test_a_name_that_is_not_an_identifier_is_rejected(self) -> None:
        # envsubst and string.Template would both ignore it, silently.
        assert_config_error(self, f'{UAT}vars = {{ "APP-HOST" = "x" }}\n', "`APP-HOST`", "not a valid variable name")
        assert_config_error(self, f'{UAT}vars = {{ "1HOST" = "x" }}\n', "`1HOST`")

    def test_a_version_variable_name_clashes(self) -> None:
        assert_config_error(
            self,
            f'[core]\npaths = "c/**"\nsha = true\n{UAT}vars = {{ CORE_VERSION = "x" }}\n',
            "`CORE_VERSION` clashes with bucket `core`'s version variable",
        )

    def test_a_digest_variable_name_clashes_even_with_digests_off(self) -> None:
        # So turning digests on later cannot break a config that loads today.
        assert_config_error(
            self,
            f'{REGISTRY}[core]\npaths = "c/**"\nsha = true\n[image.core]\ndockerfile = "Dockerfile"\n'
            f'{UAT}vars = {{ CORE_DIGEST = "x" }}\n',
            "`CORE_DIGEST` clashes with bucket `core`'s digest variable",
        )

    def test_env_is_reserved_for_the_after_hook(self) -> None:
        assert_config_error(self, f'{UAT}vars = {{ ENV = "x" }}\n', "`ENV` clashes")

    def test_a_process_variable_name_clashes(self) -> None:
        # Merged over the process env, these would change how the render and hook run.
        for name in ("PATH", "KUBECONFIG", "LD_PRELOAD", "GITHUB_TOKEN"):
            assert_config_error(
                self, f'{UAT}vars = {{ {name} = "x" }}\n', f"`{name}` clashes with a process environment variable"
            )


class TestTailnet(unittest.TestCase):
    def test_env_tables_and_the_default_operator(self) -> None:
        cfg = parse_toml('[tailnet.uat]\ntag = "tag:astronort-uat-deploy"\n')
        self.assertEqual(cfg.tailnet.operator, "tailscale-operator")
        self.assertEqual(cfg.tailnet.envs["uat"].tag, "tag:astronort-uat-deploy")
        self.assertEqual(cfg.tailnet.envs["uat"].name, "uat")

    def test_operator_is_overridable(self) -> None:
        cfg = parse_toml('[tailnet]\noperator = "ts-op"\n\n[tailnet.uat]\ntag = "tag:x"\n')
        self.assertEqual(cfg.tailnet.operator, "ts-op")

    def test_an_env_may_set_its_own_operator(self) -> None:
        cfg = parse_toml(
            '[tailnet]\noperator = "ts-op"\n\n[tailnet.uat]\ntag = "tag:x"\n'
            '[tailnet.uat-aws]\ntag = "tag:y"\noperator = "aws-op"\n'
        )
        self.assertEqual(cfg.tailnet.envs["uat-aws"], TailnetEnv(name="uat-aws", tag="tag:y", operator="aws-op"))
        self.assertIsNone(cfg.tailnet.envs["uat"].operator)

    def test_absent_section_gives_the_default(self) -> None:
        cfg = parse_toml('[a]\npaths = "a/**"\nsha = true\n')
        self.assertEqual(cfg.tailnet.operator, "tailscale-operator")
        self.assertEqual(cfg.tailnet.envs, {})

    def test_env_without_a_tag_raises(self) -> None:
        assert_config_error(self, "[tailnet.uat]\n", "`[tailnet.uat]` requires `tag`")

    def test_unknown_scalar_field_raises(self) -> None:
        assert_config_error(self, '[tailnet]\noperater = "typo"\n', "operater")

    def test_unknown_field_on_an_env_raises(self) -> None:
        assert_config_error(self, '[tailnet.uat]\ntag = "tag:x"\naudience = "y"\n', "audience")

    def test_tailnet_is_reserved_so_a_bare_tag_of_that_name_must_nest(self) -> None:
        # The escape hatch, which is what makes reserving the name non-breaking.
        cfg = parse_toml('[tags.tailnet]\npaths = "net/**"\nsha = true\n')
        self.assertIn("tailnet", cfg.paths)
        self.assertEqual(cfg.tailnet.envs, {})

    def test_warns_when_an_env_names_no_deploy_environment(self) -> None:
        stderr = parse_toml_stderr(
            '[a]\npaths = "a/**"\nsha = true\n'
            '[deploy.uat]\nnamespace = "ns"\noverlay = "k8s/uat"\n'
            '[tailnet.staging]\ntag = "tag:x"\n'
        )
        self.assertIn("`[tailnet.staging]` names no deploy environment", stderr)

    def test_no_warning_when_the_repo_declares_no_deploy_environments(self) -> None:
        # k8s-cluster: helm and kubectl, no images, no deploy envs, tailnet only.
        stderr = parse_toml_stderr('[tailnet.prod]\ntag = "tag:k8s-cluster-deploy"\n')
        self.assertNotIn("names no deploy environment", stderr)


class TestConnect(unittest.TestCase):
    ENVS = '[deploy.uat]\nnamespace = "u"\noverlay = "o"\n\n[deploy.prod]\nnamespace = "p"\noverlay = "o"\n'
    AWS = (
        '[aws-ssm]\nregion = "ap-southeast-6"\nnode_tag = "k3s-*"\nca_parameter = "/k3s/ca"\ncluster_name = "c"\n'
        'profile = "astro-admin"\n'
        '[aws-ssm.uat]\nrole = "arn:aws:iam::1:role/ci/deploy-uat"\n'
        '[aws-ssm.prod]\nrole = "arn:aws:iam::1:role/ci/deploy-prod"\nlocal_port = 7443\nprofile = "astro-prod"\n'
    )

    def test_an_environment_connects_by_tailnet_by_default(self) -> None:
        cfg = parse_toml(self.ENVS)
        self.assertEqual(cfg.deploy.envs["uat"].connect, "tailnet")

    def test_deploy_connect_is_the_default_and_an_environment_overrides_it(self) -> None:
        # `[deploy]` comes after `[deploy.prod]` on purpose: the default still reaches it.
        body = (
            '[deploy.uat]\nnamespace = "u"\noverlay = "o"\n'
            '[deploy.prod]\nnamespace = "p"\noverlay = "o"\nconnect = "none"\n'
            '[deploy]\nconnect = "aws-ssm"\n'
        )
        cfg = parse_toml(body + self.AWS)
        self.assertEqual(cfg.deploy.envs["uat"].connect, "aws-ssm")
        self.assertEqual(cfg.deploy.envs["prod"].connect, "none")

    def test_an_unknown_method_names_the_environment_and_the_methods(self) -> None:
        assert_config_error(
            self,
            '[deploy.uat]\nnamespace = "u"\noverlay = "o"\nconnect = "aws"\n',
            "deploy.uat",
            "tailnet, aws-ssm, none",
        )

    def test_an_unknown_shared_method_fails(self) -> None:
        assert_config_error(self, '[deploy]\nconnect = "ssh"\n', "[deploy].connect", "tailnet, aws-ssm, none")

    def test_aws_ssm_merges_the_shared_keys_under_the_environment(self) -> None:
        cfg = parse_toml('[deploy]\nconnect = "aws-ssm"\n' + self.ENVS + self.AWS)
        self.assertEqual(
            cfg.aws_ssm.envs["prod"],
            AwsSsmEnv(
                name="prod",
                role="arn:aws:iam::1:role/ci/deploy-prod",
                region="ap-southeast-6",
                node_tag="k3s-*",
                ca_parameter="/k3s/ca",
                cluster_name="c",
                local_port=7443,
                remote_port=6443,
                profile="astro-prod",
            ),
        )
        self.assertEqual(cfg.aws_ssm.envs["uat"].local_port, 6443)
        self.assertEqual(cfg.aws_ssm.envs["uat"].profile, "astro-admin")

    def test_an_aws_ssm_environment_without_its_keys_names_each_missing_one(self) -> None:
        assert_config_error(
            self,
            '[deploy]\nconnect = "aws-ssm"\n' + self.ENVS + '[aws-ssm]\nregion = "r"\n[aws-ssm.uat]\nrole = "x"\n',
            "`[deploy.prod]`",
            "`role`",
            "`node_tag`",
            "`ca_parameter`",
            "`cluster_name`",
        )

    def test_aws_ssm_keys_are_needed_only_by_aws_ssm_environments(self) -> None:
        aws_uat_only = '[aws-ssm]\nregion = "r"\nnode_tag = "n"\nca_parameter = "c"\ncluster_name = "k"\n[aws-ssm.uat]\nrole = "x"\n'
        prod_none = self.ENVS.replace(
            '[deploy.prod]\nnamespace = "p"\noverlay = "o"\n',
            '[deploy.prod]\nnamespace = "p"\noverlay = "o"\nconnect = "none"\n',
        )
        cfg = parse_toml('[deploy]\nconnect = "aws-ssm"\n' + prod_none + aws_uat_only)
        self.assertEqual(cfg.deploy.envs["prod"].connect, "none")
        self.assertEqual(sorted(cfg.aws_ssm.envs), ["uat"])

    def test_an_unknown_aws_ssm_key_fails(self) -> None:
        assert_config_error(self, '[aws-ssm]\nrgion = "r"\n', "rgion")
        assert_config_error(self, "[aws-ssm.uat]\nport = 1\n", "port")

    def test_a_port_must_be_an_integer(self) -> None:
        assert_config_error(self, '[aws-ssm]\nlocal_port = "6443"\n', "local_port", "integer")

    def test_an_aws_ssm_table_naming_no_deploy_environment_is_a_connection_only_environment(self) -> None:
        body = self.ENVS + self.AWS + '[aws-ssm.cluster]\nrole = "arn:aws:iam::1:role/ci/deploy-cluster"\n'
        self.assertEqual(parse_toml_stderr(body), "")
        cfg = parse_toml(body)
        self.assertNotIn("cluster", cfg.deploy.envs)
        self.assertEqual(
            cfg.aws_ssm.envs["cluster"],
            AwsSsmEnv(
                name="cluster",
                role="arn:aws:iam::1:role/ci/deploy-cluster",
                region="ap-southeast-6",
                node_tag="k3s-*",
                ca_parameter="/k3s/ca",
                cluster_name="c",
                profile="astro-admin",
            ),
        )

    def test_an_incomplete_connection_only_environment_names_each_missing_key(self) -> None:
        assert_config_error(
            self,
            self.ENVS + '[aws-ssm]\nregion = "r"\n[aws-ssm.cluster]\nrole = "x"\n',
            "`[aws-ssm.cluster]` is a connection-only environment",
            "`node_tag`",
            "`ca_parameter`",
            "`cluster_name`",
        )

    def test_an_aws_ssm_table_naming_a_deploy_environment_does_not_warn(self) -> None:
        stderr = parse_toml_stderr('[deploy]\nconnect = "aws-ssm"\n' + self.ENVS + self.AWS)
        self.assertNotIn("names no deploy environment", stderr)


class TestErrorMessageQuality(unittest.TestCase):
    def test_nested_reserved_section_error_omits_the_tags_advice(self) -> None:
        # `[tags.deploy.uat]` is not a valid tag declaration, so suggesting it
        # would send the author somewhere worse.
        with self.assertRaises(ConfigError) as ctx:
            _ = parse_toml('[deploy]\nuat = 1\n[a]\npaths = "a/**"\nsha = true\n')
        self.assertIn("deploy.uat", str(ctx.exception))
        self.assertNotIn("tags.deploy.uat", str(ctx.exception))

    def test_field_directly_under_tags_names_the_real_problem(self) -> None:
        assert_config_error(self, '[tags]\npaths = "a/**"\n', "[tags.paths]", "tag names")


_GATE_TAGS = (
    '[svc]\npaths = "svc/**"\nsha = true\nunittest_items = "svc"\n'
    '[lib]\npaths = "lib/**"\nsha = "svc"\n'
    '[inputs]\npaths = ["uv.lock", "bin/test"]\n'
    '[unittest-files]\nfiles = true\npaths = "svc/**/*_test.py"\n'
)


def _gate(body: str, tags: str = _GATE_TAGS) -> str:
    return f"{tags}[gate.backend]\n{body}"


class TestGate(unittest.TestCase):
    # SPEC: gate#config-table
    def test_parses_commands_env_and_scope(self) -> None:
        cfg = parse_toml(
            _gate(
                'cmd = ["bin/test --dirs {unittest-items} --files {unittest-files}", "bin/lint \'a b\'"]\n'
                'env = { TEST_DB_REQUIRED = "1" }\n'
                'scope = ["svc", "inputs"]\n'
            )
        )
        gate = cfg.gates["backend"]
        self.assertEqual(
            gate.commands,
            [["bin/test", "--dirs", "{unittest-items}", "--files", "{unittest-files}"], ["bin/lint", "a b"]],
        )
        self.assertEqual(gate.env, {"TEST_DB_REQUIRED": "1"})
        self.assertEqual(gate.scope, ["svc", "inputs"])

    # SPEC: gate#config-table
    def test_single_command_and_single_scope_are_string_shorthand(self) -> None:
        gate = parse_toml(_gate('cmd = "bin/test"\nscope = "svc"\n')).gates["backend"]
        self.assertEqual(gate.commands, [["bin/test"]])
        self.assertEqual(gate.env, {})
        self.assertEqual(gate.scope, ["svc"])

    def test_absent_section_means_no_gates(self) -> None:
        self.assertEqual(parse_toml(_GATE_TAGS).gates, {})

    # SPEC: gate#scope-packages
    def test_a_bucket_resolves_to_its_member_tags_and_a_custom_package_to_itself(self) -> None:
        cfg = parse_toml(_gate('cmd = "bin/test"\nscope = ["svc", "inputs"]\n'))
        self.assertEqual(scope_tags(cfg, cfg.gates["backend"]), ["inputs", "lib", "svc"])

    # SPEC: gate#custom-package-not-a-bucket
    def test_a_custom_package_stays_out_of_the_sha_buckets(self) -> None:
        cfg = parse_toml(_gate('cmd = "bin/test"\nscope = ["svc", "inputs"]\n'))
        self.assertEqual(cfg.sha_bucket, {"svc": "svc", "lib": "svc"})

    def test_gate_is_reserved_so_a_bare_tag_of_that_name_must_nest(self) -> None:
        cfg = parse_toml('[tags.gate]\npaths = "gate/**"\nsha = true\n')
        self.assertIn("gate", cfg.paths)
        self.assertEqual(cfg.gates, {})

    # SPEC: gate#config-table
    def test_malformed_tables_raise(self) -> None:
        cases = {
            "missing cmd": ('scope = "svc"\n', "requires `cmd`"),
            "missing scope": ('cmd = "bin/test"\n', "requires `scope`"),
            "empty cmd list": ('cmd = []\nscope = "svc"\n', "`cmd` is empty"),
            "empty command": ('cmd = ""\nscope = "svc"\n', "is empty"),
            "empty scope": ('cmd = "bin/test"\nscope = []\n', "`scope` is empty"),
            "unknown key": ('cmd = "bin/test"\nscope = "svc"\npaths = "x"\n', "unknown field `paths`"),
            "env not a table": ('cmd = "bin/test"\nscope = "svc"\nenv = "X=1"\n', "table of strings"),
            "env value not a string": ('cmd = "bin/test"\nscope = "svc"\nenv = { X = 1 }\n', "table of strings"),
            "junit not a string": ('cmd = "bin/test"\nscope = "svc"\njunit = 1\n', "].junit` must be a path"),
            "junit empty": ('cmd = "bin/test"\nscope = "svc"\njunit = ""\n', "].junit` must be a path"),
        }
        for label, (body, expected) in cases.items():
            with self.subTest(label):
                assert_config_error(self, _gate(body), expected)

    # SPEC: gate#junit-config
    def test_junit_names_the_report_path(self) -> None:
        cfg = parse_toml(_gate('cmd = "bin/test"\nscope = "svc"\njunit = "build/junit.xml"\n'))
        self.assertEqual(cfg.gates["backend"].junit, "build/junit.xml")
        self.assertIsNone(parse_toml(_gate('cmd = "bin/test"\nscope = "svc"\n')).gates["backend"].junit)

    # SPEC: gate#prune-after-days
    def test_prune_after_days_defaults_to_90(self) -> None:
        self.assertEqual(parse_toml(_gate('cmd = "bin/test"\nscope = "svc"\n')).gate_prune_after_days, 90)

    # SPEC: gate#prune-after-days
    def test_prune_after_days_is_read_beside_the_gate_tables(self) -> None:
        cfg = parse_toml(
            _GATE_TAGS + '[gate]\nprune-after-days = 30\n[gate.backend]\ncmd = "bin/test"\nscope = "svc"\n'
        )
        self.assertEqual(cfg.gate_prune_after_days, 30)
        self.assertEqual(list(cfg.gates), ["backend"])

    # SPEC: gate#prune-after-days
    def test_prune_after_days_must_be_a_day_or_more(self) -> None:
        # Less than a day would put the cutoff in the future and prune every record.
        for value in ("0", "-1", "1.5", '"30"', "true"):
            with self.subTest(value):
                assert_config_error(
                    self,
                    _GATE_TAGS + f"[gate]\nprune-after-days = {value}\n",
                    "prune-after-days` must be a whole number of days",
                )

    # SPEC: gate#prune-after-days
    def test_any_other_scalar_in_gate_is_an_unknown_field(self) -> None:
        assert_config_error(self, _GATE_TAGS + "[gate]\nprune-after = 30\n", "unknown field `prune-after` on `[gate]`")

    # SPEC: gate#config-table
    def test_a_gate_name_must_be_usable_in_a_ref(self) -> None:
        assert_config_error(self, _GATE_TAGS + '[gate."a b"]\ncmd = "bin/test"\nscope = "svc"\n', "gate name")

    # SPEC: gate#group-table
    def test_a_table_without_cmd_is_a_group_of_member_gates(self) -> None:
        cfg = parse_toml(
            _GATE_TAGS + '[gate.test]\ncmd = "bin/test"\nscope = "svc"\n'
            '[gate.lint]\nscope = "inputs"\n'
            '[gate.lint.check]\ncmd = "ruff check ."\nscope = "svc"\n'
            '[gate.lint.format]\ncmd = "ruff format --check ."\n'
        )
        # Config order, which is not name order.
        self.assertEqual(list(cfg.gates), ["test", "lint.check", "lint.format"])
        self.assertEqual(cfg.gates["lint.check"].group, "lint")
        self.assertIsNone(cfg.gates["test"].group)
        self.assertEqual(gate_groups(cfg), {"lint": ["lint.check", "lint.format"]})

    # SPEC: gate#group-merge
    def test_a_group_merges_its_env_and_scope_into_each_member(self) -> None:
        cfg = parse_toml(
            _GATE_TAGS + '[gate.lint]\nscope = ["inputs", "svc"]\nenv = { A = "group", B = "group" }\n'
            '[gate.lint.check]\ncmd = "ruff check ."\nscope = ["lib", "svc"]\nenv = { B = "member" }\n'
            '[gate.lint.format]\ncmd = "ruff format --check ."\n'
        )
        self.assertEqual(
            cfg.gates["lint.check"],
            GateSpec(
                commands=[["ruff", "check", "."]],
                env={"A": "group", "B": "member"},
                scope=["inputs", "svc", "lib"],
                group="lint",
            ),
        )
        self.assertEqual(
            cfg.gates["lint.format"],
            GateSpec(
                commands=[["ruff", "format", "--check", "."]],
                env={"A": "group", "B": "group"},
                scope=["inputs", "svc"],
                group="lint",
            ),
        )

    # SPEC: gate#group-table
    def test_a_malformed_group_raises(self) -> None:
        cases = {
            "no members": ('[gate.lint]\nscope = "svc"\n', "requires `cmd`"),
            "a scalar beside the members": (
                '[gate.lint]\npaths = "x"\n[gate.lint.check]\ncmd = "ruff"\nscope = "svc"\n',
                "member tables only, not `paths`",
            ),
            "two levels": ('[gate.lint.check.deep]\ncmd = "ruff"\nscope = "svc"\n', "one level only"),
            "a member without cmd": (
                '[gate.lint]\nscope = "svc"\n[gate.lint.check]\nscope = "svc"\n',
                "requires `cmd`",
            ),
            "a member named lock": ('[gate.deps.lock]\ncmd = "uv lock --check"\nscope = "svc"\n', "named `lock`"),
            "no scope anywhere": ('[gate.lint.check]\ncmd = "ruff"\n', "requires `scope`"),
            "a bad member name": ('[gate.lint."a b"]\ncmd = "ruff"\nscope = "svc"\n', "gate name"),
        }
        for label, (body, expected) in cases.items():
            with self.subTest(label):
                assert_config_error(self, _GATE_TAGS + body, expected)

    # SPEC: gate#output-name-collision
    def test_two_gates_whose_outputs_share_a_name_raise(self) -> None:
        cases = {
            "member and flat gate": '[gate.lint-check]\ncmd = "a"\nscope = "svc"\n',
            "member and group": '[gate.lint-check.x]\ncmd = "a"\nscope = "svc"\n',
        }
        member = '[gate.lint.check]\ncmd = "ruff"\nscope = "svc"\n'
        for label, other in cases.items():
            with self.subTest(label):
                assert_config_error(self, _GATE_TAGS + member + other, "share the output name `lint-check-run`")

    # SPEC: gate#cmd-no-shell
    def test_shell_syntax_is_rejected_at_parse_time(self) -> None:
        for cmd in ("bin/test && bin/lint", "bin/test | tee log", "bin/test $(whoami)"):
            with self.subTest(cmd=cmd):
                assert_config_error(self, _gate(f'cmd = "{cmd}"\nscope = "svc"\n'), "without a shell", "[gate.backend]")

    # SPEC: gate#scope-packages
    def test_scope_entry_must_be_a_bucket_or_a_tag_with_paths(self) -> None:
        tags = _GATE_TAGS + '[agg]\ndepends = "lib"\ntouched = true\n'
        cases = {
            "nope": "names no bucket or tag",
            "unittest-files": "`files = true`",
            "agg": "has no `paths`",
        }
        for entry, expected in cases.items():
            with self.subTest(entry=entry):
                assert_config_error(self, _gate(f'cmd = "bin/test"\nscope = "{entry}"\n', tags), expected)

    # SPEC: gate#placeholder-whole-token
    def test_placeholder_must_name_an_items_list_or_a_file_set(self) -> None:
        cases = {
            "bin/test {gherkin-items}": "names no `*_items` list",
            "bin/test {eval-files}": "names no `files = true` table",
            "bin/test --dirs={unittest-items}": "must be a whole argument",
        }
        for cmd, expected in cases.items():
            with self.subTest(cmd=cmd):
                assert_config_error(self, _gate(f'cmd = "{cmd}"\nscope = "svc"\n'), expected)

    # SPEC: gate#scope-is-ci-signal
    def test_a_gate_scope_counts_as_a_ci_signal(self) -> None:
        stderr = parse_toml_stderr(_gate('cmd = "bin/test"\nscope = ["svc", "inputs"]\n'))
        self.assertNotIn("no CI signal", stderr)

    # SPEC: gate#unhashable-scope-glob-raises
    def test_a_star_glob_in_a_tag_that_feeds_a_scope_raises(self) -> None:
        # Directly in the scope, and through `depends`. For an image the cost of
        # such a glob is a stale tag; for a gate it is a false pass.
        cases = {
            "direct": ('[globby]\npaths = "src/*.py"\n', "globby"),
            "dependency": ('[globby]\npaths = "src/*.py"\n[top]\npaths = "top/**"\ndepends = "globby"\n', "top"),
        }
        for label, (extra, entry) in cases.items():
            with self.subTest(label):
                assert_config_error(
                    self,
                    _gate(f'cmd = "bin/test"\nscope = "{entry}"\n', _GATE_TAGS + extra),
                    "`[globby].paths` glob `src/*.py`",
                )


# Two gates and a group, for `[gate-set]` to name.
_SET_GATES = (
    _GATE_TAGS + '[gate.test]\ncmd = "bin/test"\nscope = "svc"\n'
    '[gate.lint.check]\ncmd = "ruff check ."\nscope = "svc"\n'
)


class TestGateSet(unittest.TestCase):
    # SPEC: gate#gate-set-config
    def test_a_set_lists_gates_and_groups(self) -> None:
        cfg = parse_toml(_SET_GATES + '[gate-set.merge]\ngates = ["lint", "test"]\n[gate-set.quick]\ngates = "test"\n')
        self.assertEqual(cfg.gate_sets, {"merge": GateSet(gates=["lint", "test"]), "quick": GateSet(gates=["test"])})

    # SPEC: gate#gate-set-config
    def test_a_malformed_set_raises(self) -> None:
        cases = {
            "no gates": ("[gate-set.merge]\n", "requires `gates`"),
            "empty gates": ("[gate-set.merge]\ngates = []\n", "`gates` is empty"),
            "an unknown gate": ('[gate-set.merge]\ngates = ["test", "nope"]\n', "entry `nope` names no gate or group"),
            "an unknown field": ('[gate-set.merge]\ngates = "test"\naccept = "ci"\n', "unknown field `accept`"),
            "a bad set name": ('[gate-set."a b"]\ngates = "test"\n', "not a valid set name"),
            "not a table": ('[gate-set]\nmerge = "test"\n', "must be a table"),
        }
        for label, (body, expected) in cases.items():
            with self.subTest(label):
                assert_config_error(self, _SET_GATES + body, expected)
