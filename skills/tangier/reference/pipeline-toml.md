# `pipeline.toml` reference

Every key tangier reads. The file sits at the repo root. `--config` or `$TANGIER_CONFIG` points
elsewhere. An unknown key on any table is a config error, exit 2.

## Top-level names

Each top-level table is a tag, except these reserved names:

| Name | Configures |
| --- | --- |
| `tags` | Tags whose names collide with a reserved name. |
| `sha` | How SHA buckets hash. |
| `registry` | Where images are pushed. |
| `runners` | How `changemap explain` renders each items list. |
| `image` | How each bucket's image builds. |
| `k8s` | Which Deployments and StatefulSets each bucket's image backs. |
| `deploy` | Deploy environments, rollout tuning and the after-deploy hook. |
| `tailnet` | How CI reaches a `tailnet` environment's cluster. |
| `aws-ssm` | How CI reaches an `aws-ssm` environment's cluster. |
| `gate` | Gates and gate groups. |
| `gate-set` | Named lists of gates, selected as `@<name>`. |

A tag that needs a reserved name is written `[tags.<name>]`, such as `[tags.k8s]`. Its outputs keep
the plain name, so `[tags.k8s]` with `touched = true` emits `k8s-touched`. A name declared both bare
and under `[tags]` is an error. `depends` works across the two forms.

## Tags

```toml
[smartypants]
paths   = "service/smartypants/**"
depends = ["smartycore", "askastro-db"]
sha     = true
touched = true
```

| Key | Type | Meaning |
| --- | --- | --- |
| `paths` | string or list | Globs of the files that belong to the tag. A tag with only `depends` is an aggregator. |
| `exclude` | string or list | Globs subtracted from this tag's `paths`. Another tag can still claim the file. Also filters the tag's SHA bucket. |
| `depends` | string or list | Tags this tag depends on. A change to a dependency also selects this tag. |
| `<name>_items` | string or list | Paths added to the items list `<name>` when this tag is selected. |
| `sha` | `true` or string | `true` makes the tag a SHA bucket of its own name. A string adds the tag to that bucket. |
| `touched` | bool | Emit `<tag>-touched=true\|false` from `changemap github-outputs`. |
| `files` | `true` | Makes the table a file-set instead of a tag. See below. |

Rules:

- A glob is anchored at both ends. `**` matches any characters, `/` included. `*` and `?` stop at
  `/`. `**/README.md` matches a root `README.md` too.
- A tag that feeds a SHA bucket or a gate scope may use only literal paths and `dir/**` globs.
  `git ls-tree` cannot walk any other glob. A SHA bucket warns, and a gate scope is an error.
- A `depends` entry that names no tag is an error. So is a cycle.
- A tag with no `paths` and no `depends` warns: it can never be selected.
- A tag with no `sha`, `touched`, `*_items`, dependent or gate scope warns: it has no CI output.

## File-sets

```toml
[unittest-files]
files = true
paths = ["service/smartypants/**/*_test.py", "lib/**/*_test.py"]
```

A table with `files = true` selects changed files by its own globs, for a runner's `--files`
argument. It takes `paths` only; any other key is an error. It is never matched, expanded, hashed, touched or ignored. The
table name is its output name and its placeholder name: `unittest-files=` and `{unittest-files}`.

## `[sha]`

| Key | Default | Meaning |
| --- | --- | --- |
| `exclude` | `["**/README.md"]` | Globs removed from every bucket hash and every gate key. `exclude = []` removes nothing. |

## `[registry]`

| Key | Meaning |
| --- | --- |
| `url` | Required. Registry host and namespace, such as `registry.example.com/myorg`. An image is `<url>/<bucket>:<sha>`. |
| `mirrors` | Optional list of more registries, in the same form. `image build --push` pushes each image to every one as well as to `url`. Must not repeat `url` or each other. |

Only `url` is read. `image exists`, `image compose`, deploys and the build cache use it alone, and
a mirror is a write-only copy. To move registries, see [github-actions.md](github-actions.md). A CLI
older than `mirrors` rejects the key, so bump `tangier-version` with it.

## `[runners]`

```toml
[runners]
unittest = { cmd = "bin/test", files = "unittest-files" }
e2e      = { cmd = "bin/e2e-test" }
```

Keyed by items name, not by tag. `changemap explain` renders `<cmd> --dirs <items>`, plus
`--files <list>` when `files` names a file-set.

| Key | Meaning |
| --- | --- |
| `cmd` | Required. The runner command. |
| `files` | A `files = true` table that feeds this runner's `--files`. A name that is no file-set is an error. |

## `[image.<bucket>]`

```toml
[image.astrochat]
dockerfile = "frontend/Dockerfile"
secrets    = ["sentry_auth_token"]
```

The key must name a SHA bucket. A bucket with no `[image.*]` table still hashes, but
`build-matrix` and `image build` skip it.

| Key | Default | Meaning |
| --- | --- | --- |
| `dockerfile` | required | Path from the repo root. |
| `context` | `"."` | Build context. |
| `platform` | none | Passed to `--platform` with `image build --pull`, and the platform `image exists` checks for. For a pushed multi-platform image, see the build action's `platform-leg` and `merge-platforms` inputs instead. |
| `cache` | `true` | Use a registry layer cache, `<image>:buildcache`: `--push` reads and writes it, `--pull` only reads it. |
| `args` | `{}` | Extra `--build-arg` values. `PACKAGE_VERSION=<sha>` is always passed. |
| `secrets` | `[]` | Buildx secret ids. Each is passed as `--secret id=x,env=X` only when `X` is set. |

## `[k8s.<bucket>]`

```toml
[k8s.smartypants]
deployments  = ["smartypants", "smartypants-worker"]
statefulsets = ["smartypants-cache"]
container    = "server"
```

The key must name a SHA bucket. `tangier deploy` reads it to roll out and roll back.

| Key | Default | Meaning |
| --- | --- | --- |
| `deployments` | `[<bucket>]`, or `[]` when `statefulsets` is set | Deployments that run this image. |
| `statefulsets` | `[]` | StatefulSets that run this image. |
| `container` | `"server"` | The container that carries the image tag. |
| `version_var` | `<BUCKET>_VERSION` | The variable the manifests reference. |

A failed deploy applies each StatefulSet back as it was, then deletes its pods stuck on the failed
revision. That delete needs `delete` on `pods`. A StatefulSet must use the `RollingUpdate` update
strategy. A bucket's live tag, for `--compare-env` and `--summary`, comes from its first
Deployment, or its first StatefulSet when it has none.

A tangier release older than the `statefulsets` key rejects it. Bump
`tangier-version` in the workflows when you add it.

The version variable is the bucket name upper-cased, with `-` as `_`, plus `_VERSION`:
`astronort-lector` gives `ASTRONORT_LECTOR_VERSION`.

## `[deploy]`

```toml
[deploy]
after = "bin/sentry-release ${ENV}"
digests = true
connect = "tailnet"

[deploy.uat]
namespace     = "myorg-uat"
overlay       = "k8s/overlays/uat"
migration_job = "core-migrate-${CORE_VERSION}"
migration_version_bucket = "core"
vars = { APP_HOST = "uat.example.com", CDN_HOST = "" }

[deploy.rollout]
max_wait = 600
```

`after`, `digests`, `connect` and `rollout` are reserved names. Every other `[deploy.<env>]` table is an environment:

| Key | Default | Meaning |
| --- | --- | --- |
| `namespace` | required | The k8s namespace. |
| `overlay` | required | The kustomize overlay to render. |
| `migration_timeout` | `600` | Seconds to wait for the migration Job. |
| `migration_job` | none | The migration Job's name. `${...}` takes the deploy variables: `vars`, version and digest variables. |
| `migration_version_bucket` | none | The bucket whose prior version a rollback migrates back to. |
| `vars` | `{}` | Extra string variables for this environment, substituted beside the version variables. |
| `connect` | `[deploy] connect`, else `"tailnet"` | How CI reaches this environment's cluster: `tailnet`, `aws-ssm` or `none`. Any other value fails the load. |

`vars` is substituted wherever the version variables are: the render, `--render`, `--versions`,
the migration Job name, a rollback's prior-tag render, and `after` (its arguments and its
environment). Each name must be a shell identifier (`[A-Za-z_][A-Za-z0-9_]*`). A name may not equal
a bucket's `<BUCKET>_VERSION`, an `[image.<bucket>]`'s `<BUCKET>_DIGEST` (even with `digests` off),
`ENV`, or a process variable (`PATH`, `HOME`, `KUBECONFIG`, `LD_*`, `GITHUB_*`). An empty string is a value: `${CDN_HOST}` above renders as nothing.

`[deploy.rollout]`, shared by every environment:

| Key | Default | Meaning |
| --- | --- | --- |
| `max_wait` | `600` | Seconds to wait for the rollout. |
| `poll_interval` | `10` | Seconds between polls. |
| `crash_threshold` | `3` | Restarts that count a pod as crash-looping. |
| `rollback_migration_timeout` | `600` | Seconds to wait for the rollback migration. |
| `stuck_grace` | `60` | Seconds a container may stay in `CreateContainerConfigError`, `ImagePullBackOff` or `ErrImagePull` before the migration or rollout wait fails. |

Label the migration Job `migrate-step: pre`. Pass 1 applies it together with the ConfigMaps and
Secrets in the render that its pod reads, so those need no label.

`after` runs once a deploy has fully rolled out, never after a rollback. The string form means
`fatal = false`. The table form is `[deploy.after]` with `cmd` and `fatal`. With `fatal = true`, a
failed hook fails the deploy. `${ENV}` and each deploy variable (the env's `vars`, the version variables, and the digest
variables when on) are substituted per argument.

`digests = true` (default `false`) makes a deploy resolve each `[image.<bucket>]` tag to its
manifest digest with `regctl image digest`, before the summary, the render or any `kubectl` call.
It sets `<BUCKET>_DIGEST` (`sha256:…`) beside `<BUCKET>_VERSION`, for the render, the migration Job
name and `after`. Write `image: "<url>/<bucket>:${X_VERSION}@${X_DIGEST}"` to pin it. A tag with
no image, a missing `regctl` or a refused login exits 2 and names each failing `<bucket>:<tag>`.
With it off, `${X_DIGEST}` is left unsubstituted.

## `[tailnet]`

```toml
[tailnet]
operator = "tailscale-operator"

[tailnet.uat]
tag = "tag:myorg-uat-deploy"

[tailnet.uat-aws]
tag = "tag:myorg-uat-deploy"
operator = "aws-k8s-operator"
```

| Key | Default | Meaning |
| --- | --- | --- |
| `operator` | `"tailscale-operator"` | The Tailscale Kubernetes operator's hostname. |
| `[tailnet.<env>] tag` | required | The tailnet ACL tag a deploy to `<env>` authenticates as. |
| `[tailnet.<env>] operator` | `[tailnet] operator` | The operator for `<env>`, for an environment on another cluster. |

A `[tailnet.<env>]` that names no `[deploy.<env>]` warns, when any deploy environment exists.

## `[aws-ssm]`

For an environment whose `connect` is `aws-ssm`, or a connection-only environment: an SSM
port-forward to a cluster node, and a kubeconfig whose user runs `aws eks get-token`.

```toml
[aws-ssm]
region       = "ap-southeast-6"
node_tag     = "myorg-k3s-*"
ca_parameter = "/myorg/k3s/server-ca"
cluster_name = "myorg"

[aws-ssm.uat]
role = "arn:aws:iam::123456789012:role/ci/myorg-deploy-uat"
```

Every key may sit on `[aws-ssm]`, as a default, or on `[aws-ssm.<env>]`, which overrides it.

| Key | Default | Meaning |
| --- | --- | --- |
| `role` | required | The IAM role CI assumes through GitHub OIDC, and that signs the token. With `""`, the caller signs the token as itself; the `deploy` action needs a role, so use `""` only for an environment it does not deploy. |
| `region` | required | The AWS region of the nodes, the SSM parameter and the token. |
| `node_tag` | required | The `Name` tag of the cluster's nodes. A glob such as `myorg-k3s-*` works. |
| `ca_parameter` | required | The SSM parameter holding the API server's CA certificate, in PEM. |
| `cluster_name` | required | The cluster ID aws-iam-authenticator checks the token against. The kubeconfig context is `<cluster_name>-<env>`. |
| `local_port` | `6443` | The port the tunnel listens on at `127.0.0.1`. |
| `remote_port` | `6443` | The API server's port on the node. |
| `profile` | none | The AWS CLI profile `connect` uses when `AWS_PROFILE` is unset. It is skipped when `AWS_ACCESS_KEY_ID` is set, as in CI. |

An `[aws-ssm.<env>]` that names no `[deploy.<env>]` is a connection-only environment:
`tangier connect` opens and closes it, and `tangier deploy` never sees it. An `aws-ssm` environment
or a connection-only one missing a required key fails the load, naming each one.

## `[gate]`

| Key | Default | Meaning |
| --- | --- | --- |
| `prune-after-days` | `90` | `gate sync --prune` deletes a record whose newest run is older than this. 1 or more. |

Any other scalar under `[gate]` is an error.

## `[gate.<name>]`

```toml
[gate.test-backend]
cmd   = ["bin/test --dirs {unittest-items} --files {unittest-files}"]
env   = { TEST_DB = "1" }
scope = ["smartypants", "test-backend-inputs"]
```

| Key | Meaning |
| --- | --- |
| `cmd` | Required. A command, or a list run in order. |
| `env` | A table of strings added to each command's environment. A key input. |
| `scope` | Required. Packages whose content is a key input: SHA buckets, or tags with `paths`. |
| `junit` | A path, relative to the repo root, where the commands write a JUnit XML report. Not a key input. Put it under a path git ignores, or a pass is not recorded. |

Rules:

- A name uses letters, digits, `-` and `_`, and does not start with `-`.
- A table without `cmd` is a group. It holds `env`, `scope` and member tables only, one level deep.
  A member is `[gate.<group>.<member>]`, full name `<group>.<member>`. The member's `env` wins over
  the group's. The group's `scope` comes first. A member cannot be named `lock`.
- Output names turn `.` into `-`. Two names that give the same output are an error.
- A scope entry that is a file-set, names nothing, or is a tag with no `paths` is an error.
- A scope bucket brings in every tag in that bucket, plus each tag's transitive `depends`.

Order matters: `gate run` runs gates in config order and stops at the first failure, so put fast
gates first.

### Placeholders

A placeholder is a whole argument:

| Placeholder | Becomes |
| --- | --- |
| `{<name>-items}` | The items list `<name>`, comma-joined. |
| `{<file-set>}` | The file-set's selected files, comma-joined. |

An empty list is an empty argument. A placeholder inside a longer argument, or one that names no
list, is an error.

### Commands run without a shell

`cmd` and `[deploy] after` split into arguments at parse time and run without a shell. A token
`&&`, `||`, `|`, `;`, `>`, `>>`, `<` or `&` is an error. So is `$(` or a backtick anywhere. Put
that logic in a script and call the script.

## `[gate-set.<name>]`

```toml
[gate-set.merge]
gates = ["lint", "test-backend"]
```

| Key | Meaning |
| --- | --- |
| `gates` | Required, not empty. A gate or group name, or a list of them. |

`tangier gate run @merge` runs the set's gates once each, in config order. The set name follows
the gate name rule, and may equal a gate's or group's name. An unknown entry or any other key is an
error.

## `pipeline.local.toml`

A gitignored file beside the config that `image`, `deploy` and `connect` merge over it, so a
laptop can push to another registry or deploy to another environment without editing the
committed file. Its name is the config's stem plus `.local`: `pipeline.toml` gives
`pipeline.local.toml`, and `--config ci/x.toml` gives `ci/x.local.toml`.

```toml
[registry]
url = "ghcr.io/me/app"

[deploy.dev]
namespace = "app-dev"
overlay   = "infra/k8s/overlays/dev"

[aws-ssm.dev]
role = "arn:aws:iam::1:role/dev-deploy"
```

- It may hold only `[registry]`, `[deploy.<env>]` tables and `[aws-ssm.<env>]` tables. Anything
  else, such as `[gate]`, `[deploy] connect`, `[deploy.rollout]`, `[deploy.after]` or a scalar
  on `[aws-ssm]`, exits 2 with an error that names the key.
- A table the config lacks is added. A table the config has merges key by key, and so does a
  nested table such as `[deploy.uat.vars]`. A list or a scalar replaces: `mirrors = []` clears
  the mirrors. A key cannot be removed, only replaced.
- The merged config must pass the same checks as the config. An error then names both files, as
  `pipeline.toml + pipeline.local.toml: ...`.
- A command that applies it prints `tangier: applying local overrides from <path>` on stderr.
- `changemap`, `gate` and `tailnet` never read it, so change maps and gate records do not depend
  on who ran them.

Add it to the repo's `.gitignore`. A committed copy would apply in CI too.
