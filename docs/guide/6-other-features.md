# 6. Other features

tangier also deploys the images it builds, reaches the cluster to deploy to, and checks the network
path to it. All three read the same `pipeline.toml`. Keys are in the
[`pipeline.toml` reference](../../skills/tangier/reference/pipeline-toml.md#deploy).

## `tangier deploy`

`tangier deploy <env>` puts this commit's images on a Kubernetes environment:

1. Render the kustomize overlay **once**, substituting each `<BUCKET>_VERSION`.
2. Apply the migration Job, the objects labelled `migrate-step=pre`, together with the ConfigMaps
   and Secrets from the render that the Job's pod reads. Wait for the Job.
3. Apply everything, from the same rendered bytes. Re-applying step 2's objects is then a no-op.
4. Wait for every Deployment and StatefulSet in `[k8s.*]` to roll out.

Step 2 is what lets a first deploy into an empty namespace work: the Job's inputs exist before its
pod starts, so they do not need the `migrate-step=pre` label. A ConfigMap or Secret that is not in
the render, such as one secretmgr provides, must already exist.

With no Deployment or StatefulSet in `[k8s.*]`, the deploy warns, skips step 4 and the rollback,
and exits 0.

A migration failure exits 1 with no rollback: nothing has touched the workloads yet, so the old
pods still serve. A Job with a `Failed` condition stops the wait at once. A rollout that times out
or crash-loops re-runs the prior version's migration, rolls each Deployment back, and exits 1.

A StatefulSet rolls back differently. Before it applies anything, the deploy reads each StatefulSet
in `[k8s.*]`. On failure it applies that copy back, then deletes the StatefulSet's pods that are
not Ready and run another revision. Kubernetes calls this a forced rollback: with the default `OrderedReady` pod
policy, the controller waits for a broken pod to become Ready before it replaces it, and that never
happens. The delete needs `delete` on `pods`. Without it, the deploy prints the pods to delete by
hand. A StatefulSet that the deploy created is left as it is.

Both waits also stop when a container stays in `CreateContainerConfigError`, `ImagePullBackOff` or
`ErrImagePull` for longer than `[deploy.rollout] stuck_grace` (default 60 seconds), and print the
kubelet's message. Waiting longer would not help: the kubelet retries those forever. The rollout
wait looks only at the pods of the `[k8s.*]` workloads, through each one's selector in the render,
so another app's broken pod in the namespace does not roll the deploy back.

```toml
[deploy.uat]
namespace     = "astronort-uat"
overlay       = "k8s/overlays/uat"
migration_job = "smartypants-migrate-${SMARTYPANTS_VERSION}"
migration_version_bucket = "smartypants"

[k8s.smartypants]
deployments  = ["smartypants", "smartypants-worker"]
statefulsets = ["smartypants-cache"]
```

A StatefulSet must keep the default `updateStrategy` of `RollingUpdate`. `kubectl rollout status`
refuses `OnDelete`, so such a deploy always times out. The deploy warns when it finds one.

Read-only modes show what a deploy would do:

```sh
tangier deploy --render uat        # the manifests
tangier deploy --versions uat      # the variables a deploy substitutes
tangier deploy --compare-env uat   # computed tags against what is live
```

`--summary` writes the comparison table to `$GITHUB_STEP_SUMMARY`, or stdout, before it applies
anything. The first apply overwrites the tags the table reads.

`[deploy] after` runs a command once a deploy has fully rolled out, never after a rollback:

```toml
[deploy]
after = "bin/sentry-release ${ENV}"
```

The command runs without a shell. A failed hook does not fail the deploy unless the table form sets
`fatal = true`.

### Pin images by digest

A tag can be overwritten, and the cluster then pulls the new bytes on its next pull. To pin each
image to the exact bytes the deploy chose, turn on digests:

```toml
[deploy]
digests = true
```

Before it touches the cluster, `tangier deploy` then asks the registry for the digest of each
`[image.<bucket>]` tag, and sets `<BUCKET>_DIGEST` (`sha256:…`) beside `<BUCKET>_VERSION`. Write
both into the image reference:

```yaml
image: "registry.example/myapp/smartypants:${SMARTYPANTS_VERSION}@${SMARTYPANTS_DIGEST}"
```

The kubelet pulls by digest, and the tag stays in the reference for people to read. For a
multi-platform image, the digest is the index's, so each node still picks its own platform.

The lookup needs `regctl` and a registry login. The deploy action installs `regctl`, and logs in
when given `registry-password` or `aws-role-arn`.

- If a tag has no image, `regctl` is missing, or the registry refuses the login, the deploy exits
  2 before the summary, the render or any `kubectl` call. The error names each failing
  `<bucket>:<tag>`.
- `--render` and `--versions` look the digests up too.
- On a rollback, the prior-tag migration uses the prior tag's digest. If that lookup fails, the
  deploy skips the migration and still rolls each Deployment and StatefulSet back.

With `digests` off, `${X_DIGEST}` is not substituted, so a manifest that uses it fails at apply.

### One overlay, two clusters

`[deploy.<env>] vars` sets extra variables for one environment, and `[tailnet.<env>] operator`
picks that environment's cluster. Together they deploy one overlay to two clusters under different
hostnames:

```toml
[deploy.uat-aws]
namespace = "astronort-uat"
overlay   = "infra/k8s/overlays/uat-aws"
vars      = { APP_HOST = "uat2.askastro.ai", API_HOST = "api-uat2.askastro.ai", CDN_HOST = "" }

[tailnet.uat-aws]
tag      = "tag:astronort-uat-deploy"
operator = "askastro-k8s-operator"
```

An empty string renders as nothing. The rules for `vars` names are in the
[`pipeline.toml` reference](../../skills/tangier/reference/pipeline-toml.md#deploy).

## How CI reaches the cluster

Each deploy environment names how CI reaches its cluster, in `connect`:

- `tailnet` (the default) joins the Tailscale tailnet as the environment's deploy identity and points
  `kubectl` at the Tailscale Kubernetes operator. See [`tangier tailnet`](#tangier-tailnet).
- `aws-ssm` assumes the environment's IAM role through GitHub OIDC, opens an SSM port-forward to a
  cluster node, and writes a kubeconfig whose user signs an `aws eks get-token` token.
- `none` uses the kubeconfig the calling job has already selected.

`[deploy.<env>] connect` wins, then `[deploy] connect`, then `tailnet`. An `aws-ssm` environment
takes its settings from `[aws-ssm.<env>]` over the shared `[aws-ssm]` defaults, and the load fails
when one of `role`, `region`, `node_tag`, `ca_parameter` or `cluster_name` is missing. A repo whose
UAT and prod run on AWS, and whose older prod still runs on a cluster reached over the tailnet,
writes:

```toml
[deploy]
connect = "aws-ssm"

[deploy.prod-legacy]
namespace = "astronort-prod"
overlay   = "infra/k8s/overlays/prod-legacy"
connect   = "tailnet"

[aws-ssm]
region       = "ap-southeast-6"
node_tag     = "askastro-k3s-*"            # the Name tag of the cluster's nodes
ca_parameter = "/askastro/k3s/server-ca"  # SSM parameter holding the API server's CA
cluster_name = "askastro"                 # aws-iam-authenticator's cluster ID
profile      = "askastro-admin"           # the SSO profile a laptop uses; CI's keys skip it
# local_port = 6443, remote_port = 6443   # the defaults

[aws-ssm.uat]
role = "arn:aws:iam::606311892834:role/ci/askastro-deploy-uat"

[aws-ssm.prod]
role = "arn:aws:iam::606311892834:role/ci/askastro-deploy-prod"

[tailnet.prod-legacy]
tag = "tag:astronort-prod-deploy"
```

The `deploy` action reads the method with `tangier connect show <env>` and runs only that method's
steps.

An `[aws-ssm.<env>]` table with no `[deploy.<env>]` is a connection-only environment. You can open
and close it, but not deploy to it. It suits a scope no deploy environment covers, such as a
cluster-admin role:

```toml
[aws-ssm.cluster]
role = "arn:aws:iam::606311892834:role/ci/askastro-deploy-cluster"
```

When your profile already has access to the cluster, set `role = ""`, and the token is signed as you.
The `deploy` action needs a role to assume, so keep this for environments it does not deploy:

```toml
[aws-ssm.trial]
role    = ""
profile = "askastro-trial"
```

To break glass from a laptop, sign in with a profile that can use SSM and EC2 on the cluster's nodes
and can assume the role, then open the same tunnel CI uses:

```sh
KUBECONFIG=$(tangier connect open uat)
export KUBECONFIG
kubectl auth whoami
tangier connect close uat
```

Export on its own line: `export KUBECONFIG=$(...)` succeeds even when `open` fails.

The kubeconfig's context is `<cluster_name>-<env>`, here `askastro-uat`, so the kubeconfigs of several
environments merge. To use their tunnels at the same time, give each environment its own `local_port`.

`open` uses `AWS_PROFILE` when it is set. Otherwise it uses `[aws-ssm] profile`, unless
`AWS_ACCESS_KEY_ID` is set, as in CI. The tunnel
outlives the command. A second `open` of the same environment reuses it and prints the same
kubeconfig path, and `close` stops it. When the credentials check fails under a profile, as when
its SSO login has expired, `open` exits 3,
says to run `aws sso login --profile <name>`, and ends with the line
`tangier connect: needs-login profile=<name>`, so a tool can log in and try once more.

In a script or a CI step, pass `--owner-pid $$`, and the tunnel stops within about 5 seconds of the
script's shell exiting, however it exits:

```sh
set -e
KUBECONFIG=$(tangier connect open uat --owner-pid $$)
export KUBECONFIG
kubectl diff -k infra/k8s/overlays/uat
```

A reused tunnel keeps the owner it was opened with, or none, so it can stop while a second script
still uses it. For scripts that overlap, open the tunnel first without an owner, and close it after
the last one. A tunnel whose owner has already exited is replaced.

`open` needs the AWS CLI v2 and the Session Manager plugin. The rest is in the
[CLI reference](../../skills/tangier/reference/cli.md#connect).

### Deploy from a laptop to another environment

To push and deploy your own code to an environment the committed `pipeline.toml` does not
describe, write a `pipeline.local.toml` beside it and add it to `.gitignore`:

```toml
[registry]
url = "ghcr.io/me/astronort"

[deploy.dev]
namespace = "astronort-dev"
overlay   = "infra/k8s/overlays/dev"

[aws-ssm.dev]
role = "arn:aws:iam::606311892834:role/ci/askastro-deploy-dev"
```

`tangier image`, `deploy` and `connect` merge it over `pipeline.toml` and say so on stderr. Other
commands ignore it. What it may hold is in the
[`pipeline.toml` reference](../../skills/tangier/reference/pipeline-toml.md#pipelinelocaltoml).

## `tangier tailnet`

A `tailnet` environment's CI reaches the cluster over a Tailscale tailnet. Each environment names
the tailnet ACL tag that its deploys authenticate as:

```toml
[tailnet.uat]
tag = "tag:astronort-uat-deploy"
```

`tangier tailnet check uat` walks the path from this machine to the cluster: Tailscale up, `kubectl`
pointed at the operator, the API server answering, and this node carrying the environment's tag.
It stops at the first broken link and names the command that fixes it.

In CI, the `tailnet` action connects the runner and configures `kubectl`, and the `deploy` action
adds `tangier deploy <env> --summary`. Their inputs are in the
[actions reference](../../skills/tangier/reference/github-actions.md#shipped-actions). Read the
[tailnet action guide](../actions/tailnet.md) before changing a workflow that deploys: the
`environment:` line on the calling job is what keeps a uat job out of prod.
