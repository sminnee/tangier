# CLI reference

Every command and flag. `tangier <command> --help` prints the same flags for the installed version.

```sh
tangier [--config PATH] <group> <command> [args]
```

`--config` defaults to `$TANGIER_CONFIG`, then `pipeline.toml`. A missing or malformed config
exits 2, except for `tailnet check`, `gate status --all` and `gate cancel`, which run without one.
`gate status --all` and `gate cancel --all` work from any directory, even outside a git repo. Any
other tangier error prints `error: ...` and exits 2.

`image`, `deploy` and `connect` also read `<stem>.local.toml` when it sits beside the config, and
merge it over the config. They then print `tangier: applying local overrides from <path>` on
stderr. Other groups never read it. See [`pipeline.local.toml`](pipeline-toml.md#pipelinelocaltoml).

`tangier --version` prints the installed version, such as `tangier 0.3.1`. A source checkout prints
`tangier 0.0.0.dev0`.

## Shared flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `--base REF` | `origin/main` | The diff runs from the merge base of `REF` and `--head`. |
| `--head REF` | `HEAD` | The commit to read. For `gate key` and `gate verified`, no `--head` means the working tree. |
| `--no-expand` | off | Skip `depends` expansion. For debugging. |
| `--full` | off | Answer as if every tag changed. Reads no diff, so `--base` is ignored and a shallow checkout works. |

`--full` fills every items list, sets every `touched` tag to `true`, and fills each file-set with
every tracked file its globs match. It is the switch for a nightly or any "run everything" build.

An unreadable `--base` gives an empty diff for the `changemap` commands, not an error. A gate with a
placeholder and no record fails instead. See `gate run`.

## `changemap`

Which tags a diff touches, and what that means for CI.

| Command | Flags | Output |
| --- | --- | --- |
| `changemap list` | `--graph` | Each tag and its globs. `--graph` prints each tag's `depends` instead. |
| `changemap list-ignored` | `--base`, `--head` | Changed files that match no tag. |
| `changemap explain` | `--base`, `--head`, `--no-expand`, `--full`, `--files GROUP=CSV` | Markdown: modified tags with their files, dependent tags, and each runner's invocation. |
| `changemap items <name>` | `--base`, `--head`, `--no-expand`, `--full` | One path per line of the items list `<name>`. An unknown name prints nothing and exits 0. |
| `changemap github-outputs` | `--base`, `--head`, `--no-expand`, `--full` | The answer set as `name=value` lines. |
| `changemap build-matrix` | `--base`, `--head`, `--no-expand`, `--full`, `--missing` | The buckets to build, as a JSON array. |
| `changemap sha [<bucket>]` | `--all`, `--github-notice`, `--head` | One bucket's hash, or every bucket's. |

`explain --files GROUP=CSV` repeats. It passes a file-set's list into that runner's `--files`. A
pair with no `=` exits 2. With `--full`, each file-set's complete list is the default. An empty
items list renders `--dirs ""`, and an empty file-set adds no `--files`.

### `changemap github-outputs`

Echoes each line to stdout, and appends it to `$GITHUB_OUTPUT` when that is set. Names come from the
config:

| Output | Value | From |
| --- | --- | --- |
| `<bucket>-sha` | the bucket's 10-hex hash | each SHA bucket |
| `<name>-items` | comma-joined paths, or empty | each `<name>_items` |
| `<tag>-touched` | `true` or `false` | each tag with `touched = true` |
| `<file-set>` | comma-joined files, or empty | each `files = true` table |

### `changemap build-matrix`

| Output | Value |
| --- | --- |
| `build-packages` | JSON array of buckets that have an `[image.*]` table and whose hash moved, such as `["astrochat","smartypants"]`. |
| `build-packages-empty` | `true` when the array is empty. An empty `strategy.matrix` is an error in GitHub Actions, so guard on this. |

A bucket reached only through `depends` is included: its hash moved. With `--full`, every bucket
with an `[image.*]` table is included.

With `--missing`, only the buckets whose tag the primary registry lacks are included, by the same
check as `image exists`. It needs `regctl` and a registry login. It exits 0 with the outputs, or 2
with no outputs on a registry or config error.

### `changemap sha`

| Form | Output |
| --- | --- |
| `sha <bucket>` | The hash. An unknown bucket exits 2. |
| `sha --all` | `<BUCKET>_VERSION=<sha>` per bucket, for `export $(tangier changemap sha --all)`. |
| `sha --all --github-notice` | A markdown table, skipping buckets that end `-base`. |

## `image`

Content-addressed image tags and builds. A tag is the bucket's hash.

| Command | Flags | Behaviour | Exit |
| --- | --- | --- | --- |
| `image tag <bucket>` | `--head` | Print the bucket's tag. | 0, or 2 for an unknown bucket |
| `image exists <bucket>` | `--tag`, `--head` | Print `exists` or `missing`: the tag holds the image's `platform` when set, else the tag exists. Needs `regctl`. | 0 exists, 1 missing, 2 no `regctl` or a registry error |
| `image build <bucket>...` | see below | Push or pull each bucket's image, building those that are not published. | 0, or the first failed step's exit code |
| `image merge <bucket>...` | `--platforms`, `--no-mirrors`, `--tag`, `--head` | Join each bucket's `image build --leg` pushes into one multi-platform image and publish it. See below. | 0, or the first failed step's exit code |
| `image registries` | `--no-mirrors` | Print `[registry] url`, then each `[registry] mirrors` entry, one per line. `--no-mirrors` prints `url` only. The build action reads it to choose its logins. | 0 |
| `image compose <template>` | `--head` | Print the template with each `[[bucket]]` replaced by `<registry>/<bucket>:<sha>`. | 0 |

`image build` flags:

| Flag | Meaning |
| --- | --- |
| `--push` | Push to `[registry] url` and every `[registry] mirrors` entry, read and write the registry cache, and also tag `:latest`. Skip the build when the tag exists, whatever platforms it holds. |
| `--pull` | Get each image into the local Docker daemon: `docker pull` a published tag, else build with `--load`, reading the registry cache but never writing it. Not buildx's `--pull`. `--load` is an old name for it. |
| `--no-mirrors` | With `--push`, push to `[registry] url` only. |
| `--force` | Build even when the tag is already published. |
| `--jobs N` | Builds to run at a time. Default 2. With more than one, each build's output prints whole when it ends. |
| `--tag TAG` | Use this tag instead of the bucket's hash. One bucket only. |
| `--head REF` | Hash the bucket at this commit. |
| `--secret id=<id>` | An extra buildx secret id. Passed only when its upper-cased variable is set. Repeats. |
| `--leg` | With `--push`: build the Docker daemon's own platform as one leg of a multi-platform image, for `image merge`. See below. |
| `--buildx-arg=ARG` | An extra argument passed verbatim to `docker buildx build`, just before the context, such as `--buildx-arg=--provenance=false`. Write it with `=`. Repeats. |
| `--print` | Print the command line and exit. Needs no registry. |

One of `--push` and `--pull` is required. Every bucket is checked before any pull or build: an
unknown bucket, or one that must be built and has no `[image.<bucket>]`, exits 2.

With `--push`, `image build` probes every destination for the tag first:

- Every one has it: skip.
- Some have it: `regctl image copy` it from the first that has it to each that lacks it, with no
  build. `:latest` does not move.
- None has it: build once and push every tag to every destination. The cache is on `url` only.

With `--pull`, it probes `url` only: a tag that holds the target platform is pulled, otherwise
built. The target is `[image.<bucket>] platform` when set, else the Docker daemon's platform.
Mirrors are ignored. Both need `regctl`. A probe that fails for any reason but "not found", such as an auth or
network error, exits 2 before any build.

A bucket with uncommitted changes under its paths is never reused. `--pull` builds it, and its line
ends `(uncommitted changes: <files>)`. `--push` exits 2 and names the files.

`--force` builds every bucket. `--print` shows each full command and probes nothing. A failed build
does not stop the others. `image build` prints one line per bucket, `<status> <bucket>`, where status
is `built`, `pulled`, `skipped`, `copied`, `build failed`, `pull failed` or `copy failed`. A `--pull`
of a bucket whose spec sets `platform` pulls that platform.

With one bucket, `image build` also emits `tag=<sha>` and `built=true|false` to stdout and
`$GITHUB_OUTPUT`, except with `--print`. `built` is `false` when the build was skipped, copied,
pulled or failed.

### Multi-platform images

One image for several platforms is built on native runners, one per platform, then joined:

1. On each runner, `image build <bucket> --push --leg` reads the platform from the Docker daemon
   (`docker version`), builds it with `--platform` set to that, and pushes `<url>/<bucket>:<sha>-<os>-<arch>`
   (`/` becomes `-`, so `linux/arm/v7` gives `-linux-arm-v7`). It pushes to `url` only, with no
   `:latest` and no mirror. Its cache ref is `:buildcache-<os>-<arch>`. It skips when `:<sha>`
   already holds its platform, or its leg tag exists. It emits `tag=<sha>`, the final tag.
2. `image merge <bucket> --platforms linux/amd64,linux/arm64` probes `:<sha>` on every destination:
   - every destination holds every platform: skip;
   - `url` holds every platform: `regctl image copy` its `:<sha>` and `:latest` to each destination
     that does not;
   - otherwise: `docker buildx imagetools create` joins one source per platform into `:<sha>` and
     `:latest` on `url`, then copies both to each mirror. A platform's source is its leg tag, else
     `:<sha>` when that already holds it, such as an image published amd64-only before. A platform
     with neither exits 2 and names it, before anything is pushed. So does a `--platforms` entry
     that is not `os/arch[/variant]`.

   It prints `merged`, `copied` or `skipped` per bucket, and emits `tag` and `built` for one
   bucket, as `image build` does. It needs at least two platforms, `regctl`, and `docker` to join.

`--leg --print` shows this host's leg, because a dry run must work with no Docker daemon. A real run builds the daemon's platform.

## `deploy`

```sh
tangier deploy <env> [--summary] [--head REF]
tangier deploy --render <env>
tangier deploy --versions <env>
tangier deploy --compare-env <env>
```

| Flag | Meaning |
| --- | --- |
| `<env>` | Render, migrate, apply, wait, and roll back on failure. |
| `--render ENV` | Print the manifests a deploy would apply, with digests substituted when `[deploy] digests = true`. Read-only. |
| `--versions ENV` | Print the variables a deploy substitutes: the env's `vars`, the version variables, and the `_DIGEST` variables with `[deploy] digests = true`. Read-only. |
| `--compare-env ENV` | Print a markdown table of computed tags against the live environment. Read-only. |
| `--summary` | Write that table to `$GITHUB_STEP_SUMMARY`, or stdout, before deploying. Not with the read-only flags. |
| `--head REF` | Compute versions at this commit. |

Exit codes: 0 rolled out, or no `[k8s.*]` workloads to wait for; 1 a migration or rollout failure, or a stuck pod; 2 unknown environment,
bad config, no `kubectl`, a failed `[deploy] digests` lookup, or a render kubectl cannot read. A
fatal `[deploy] after` hook that fails also exits non-zero.

## `tailnet`

| Command | Behaviour |
| --- | --- |
| `tailnet check [<env>]` | Check, in order: `tailscale` installed and up, `kubectl` installed, a context selected, the context is the operator's, the API server answers, and with `<env>`, this node carries `[tailnet.<env>] tag`. Stops at the first failure with the command that fixes it, exit 2. |

## `connect`

| Command | Behaviour |
| --- | --- |
| `connect show <env>` | Print `connect=<method>` as `$GITHUB_OUTPUT` lines, and for `aws-ssm` also `aws-role=`, `aws-region=` and, when a profile applies in the caller's environment at that moment, `aws-profile=`. `<env>` is a `[deploy.<env>]` or a connection-only `[aws-ssm.<env>]`. An unknown environment exits 2 and lists both kinds. |
| `connect open <env> [--dir DIR] [--owner-pid PID]` | Open an `aws-ssm` environment's tunnel and print its kubeconfig's path. See below. |
| `connect close <env> [--dir DIR]` | Stop the session `open` recorded in `DIR` (default `~/.kube/tangier/<env>`) and drop the record. It signals only a process that still runs `ssm start-session` to the environment's `local_port`. Exits 0 whether or not a tunnel ran; another method exits 2. |

`connect open`, for an `aws-ssm` environment:

- Picks a running node named `node_tag` that SSM reports online, and starts the port-forward in the background.
- Writes a mode-600 kubeconfig, records the session in `DIR/session.pid` and any owner in `DIR/owner.pid`, and prints the kubeconfig's path once the local port answers.
- The kubeconfig's context, cluster and user are all named `<cluster_name>-<env>`, so kubeconfigs of several environments merge. Tunnels open at the same time need a different `local_port` each.
- The token command carries `--role-arn` unless the caller already is the role, or `role` is `""`.
- With `--owner-pid PID`, the tunnel stops within about 5 seconds of that process exiting. In a script, pass `--owner-pid $$`. Without it, the tunnel runs until `connect close`, or until the CI runner cleans up at job end. A PID that is not positive, or that names no process you can signal, exits 2 and starts nothing.
- Every `aws` call runs under the profile that applies: `AWS_PROFILE`, else none when `AWS_ACCESS_KEY_ID` is set, else `[aws-ssm] profile`. The kubeconfig pins it.
- When a live session recorded in `DIR` still answers, it prints the same path and starts no second one. The credentials and token checks run first. A reused tunnel keeps its kubeconfig, the profile pinned in it, and its owner, or lack of one. To change the owner, run `connect close` first. A tunnel whose owner has exited is replaced, not reused.
- When the credentials check fails under a profile, it exits 3. The last stderr line is `tangier connect: needs-login profile=<name>`.
- Any other failure names its cause, leaves no session running, and exits 2. So does another method, or a usage error.
- `DIR` defaults to a new directory under `$RUNNER_TEMP`, which is never reused, else `~/.kube/tangier/<env>`.

## `gate`

A selector is a gate's full name, such as `lint.check`, a group's name, which selects every
member, or `@<set>`, which selects every gate in a `[gate-set.<set>]`. An unknown selector exits 2.

`TANGIER_RUNNER_KIND` sets the `kind` a run records: `local`, `ci` or `queue`. Any other value
exits 2. It does not change whether `gate run` starts a job: only `CI` does.

| Command | Flags | Behaviour | Exit |
| --- | --- | --- | --- |
| `gate run <selector>...` | `--all`, `--base`, `--read-only`, `--full`, `--direct`, `--no-fail-fast`, `--dry-run`, `--debug`, `--accept`, `--wait` | Run each gate on the working tree, in config order, unless it is verified or not needed. The first gate that fails or errors stops the run. Then publish the records it wrote: pull `origin`'s records and push only those, with 3 attempts against a racing `origin`. A failed publish warns and does not change the exit code. Outside CI and `--dry-run`, start a job and return once it starts; `--wait` waits for it, up to an hour. While another job in this worktree runs, `--wait` queues behind it, and a plain run starts nothing and exits 2. Over the machine's `max-running` limit, the job is `queued` until a slot frees. | the first non-zero code, 2 when another job runs or the memory cap cannot be set, or 3 when the job is still queued or running |
| `gate wait [<selector>...]` | `--job N[,N...]` | Wait up to an hour for this worktree's latest job, or the listed jobs from any worktree, or only the selected gates. Print a queued job's place when it changes. On a terminal, stream the log. Elsewhere, print each gate's start and result and the log tail of a failure. After a failed gate that ran with more load than CPUs, print a load note. For a job stopped by `gate cancel`, print who cancelled it and why. | 0 passed, 1 failed or cancelled, 2 no such job, 3 still queued or running |
| `gate status` | `--job N[,N...]`, `--since` (default `8h`), `--running`, `--all`, `--json`, `--watch`, `--usage-every SECONDS` (default `5`) | Print this worktree's recent jobs, each gate's key and state, and which results are stale. The latest job always shows. `--running` shows only queued and running jobs. `--all` shows every worktree's jobs, each with its worktree. The first line gives the machine's slots, any per-job limits (`per job: 4 CPUs, 8G`), load, and the CPU and memory its gate jobs use; each unfinished job line adds its own `cpu 230%  mem 1.2G`. `--json` prints `{"machine", "running", "queued", "recent", "not_found"}`; see below. `--watch` keeps running and prints each job and gate change as it happens; see below. | 0 |
| `gate cancel` | `--job N` or `--all`, `--reason TEXT` | Stop this worktree's latest job, job N, or with `--all` every queued and running job on the machine, in one 10-second grace period. Unfinished gates become `cancelled`. Each job's waiter prints who cancelled it, with the reason. | 0 |
| `gate list` | | Print every gate in config order, with a group's members indented under a `<group> (group)` line. | 0 |
| `gate key [<selector>]` | `--head` | Print the key. A group, or no selector, prints `<name> <key>` per gate, and nothing when any gate fails closed. | 0, or 2 when a scope entry matches no file |
| `gate verified <selector>` | `--head`, `--accept` | Print `verified` or `unverified`. A group needs every member. | 0 verified, 1 unverified |
| `gate sync` | `--prune` | Sync gate and failure records with `origin`: pull, merge runs, and push. `--prune` also deletes records whose newest run is older than `[gate] prune-after-days`, locally and on `origin`. Makes 3 attempts against a racing `origin`. | 0, or 2 |
| `gate stats [<selector>...]` | `--since` (default `30d`), `--ci` or `--local`, `--top N` (default 20), `--no-fetch`, `--json` | Fetch every pass and failure record, then print each gate's runs, pass rate, median and p90 time for passes and failures, median load per CPU and flaky keys, then the tests and files that failed most. A flaky key gave both a pass and a failure. | 0 |
| `gate github-outputs` | `--base`, `--head`, `--accept`, `--full`, `--summary` | Each gate's and group's status. | 0 |

### `gate run` flags

| Flag | Effect |
| --- | --- |
| `--all` | Every gate, in config order. Not with a selector. |
| `--read-only` | Reuse a record, but write none. |
| `--full` | Skip the need test and every record. Fill each placeholder with its complete list. Needs no merge base. |
| `--direct` | A light check: ignore `depends`. A gate is needed only when its scope tags' own paths change, and each list holds only the tags the diff matched. A pass that this narrowed writes no record. |
| `--no-fail-fast` | Run every gate, so one run reports every failure. Without it, the gates after a failure are named on stderr as not run, and in a job end `cancelled`. |
| `--wait` | Wait for the job, up to an hour of wall-clock time, and exit with the gates' code, or 3 if it is still running. Without it, `gate run` returns once the job starts. |
| `--dry-run` | Print each gate's status, comparator, reason and commands. Run and write nothing. |
| `--debug` | Print the comparator walk, each run read with how long it took and whether `--accept` took it, the changed files, and each list, to stderr. |
| `--accept RAN_ON` | Count only runs from this runner: `ci`, `local`, `queue`, or `field=value,...` over `kind`, `provider`, `event`, `ref`, `workflow` and `job`. Repeats; any match counts. |

| Flags | Tests need | Reads a record | Writes a record |
| --- | --- | --- | --- |
| none | yes | yes | yes |
| `--read-only` | yes | yes | no |
| `--full` | no | no | yes |
| `--read-only --full` | no | no | no |
| `--direct` | own scope only | yes | only when the lists did not narrow |

Each gate prints one of:

- ``gate `<name>`: verified (...), nothing to run`` — a record matches this content.
- ``gate `<name>`: not-needed for this diff (...)`` — no key input changed, or every list is empty.
- the commands' output, then ``passed in <time>, recorded as <ref> (local|ci)``, ``passed in <time>, no record written (--read-only)``, or ``failed in <time> (exit <code>)``.

A failed run writes a failure record, `refs/tangier/failures/<gate>/<key>`, and publishes it. It
never verifies a gate. `--read-only` and `--dry-run` write none. A gate with `junit = "<path>"`
deletes that file before its commands run, then reads it.

Jobs live in `~/.tangier/` (`TANGIER_HOME` moves it). `[jobs] max-running` in
`~/.tangier/config.toml` caps how many run at once on the machine (default 4). On Linux,
`[jobs] cpus` pins each job to that many CPUs, spread across slots, and `[jobs] memory` (as `"8G"`) caps each job's
process tree; `gate run` exits 2 when the memory cap cannot be set. See
[setup.md](../setup.md#gate-jobs-on-this-machine).

`gate run` exits 1 without a record when the working tree changed during the run. A gate with a
placeholder exits 2 when `--base` has no merge base and no record covers the tree; `--full` avoids
this.

### `gate status --json`

```json
{
  "machine": {"slots_in_use": 3, "max_running": 4, "job_cpus": 4, "job_memory_bytes": 8589934592, "queued": 2,
              "load": 5.2, "cpus": 10, "memory_total_bytes": 34359738368,
              "jobs_cpu_percent": 412.0, "jobs_rss_bytes": 6012340224},
  "running": [{"id": 14, "state": "running", "usage": {"cpu_percent": 230.4, "rss_bytes": 1288490188, "processes": 7}, ...}],
  "queued": [...],
  "recent": [...],
  "not_found": [9]
}
```

`machine` covers every worktree, whatever the flags. `running` holds `running`, `stopping` and
`orphaned` jobs, `queued` is in queue order, and `recent` holds finished jobs, newest first.
Each job also has `pid`, `head`, `tree`, `dirty`, `base`, `started`, `code`, `stale`, `log`,
`worktree`, `git_dir`, `queue_position`, `cancelled` and `gates`. `usage` sums the job's process
group from one `ps`: CPU as a percentage of one CPU (a recent average on macOS, a lifetime
average on Linux) and resident memory. It is null once no process in the group lives. Work a job
hands to a daemon, such as Docker's, is not counted. `jobs_cpu_percent` and `jobs_rss_bytes` are
null when no job is unfinished or `ps` cannot run.

### `gate status --watch --json`

One JSON object per line. The first is the status, then one per change as it happens, with a `usage` line per unfinished job every `--usage-every` seconds:

```json
{"type":"status","time":"2026-10-21T00:03:04+00:00","machine":{...},"running":[],"queued":[],"recent":[],"not_found":[]}
{"type":"job","time":"...","previous":null,"job":{"id":14,"state":"queued",...}}
{"type":"job","time":"...","previous":"queued","job":{"id":14,"state":"running",...}}
{"type":"gate","time":"...","job_id":14,"previous":"pending","gate":{"name":"lint","state":"running",...}}
{"type":"usage","time":"...","job_id":14,"usage":{"cpu_percent":230.4,"rss_bytes":1288490188,"processes":6}}
{"type":"gate","time":"...","job_id":14,"previous":"running","gate":{"name":"lint","state":"passed",...}}
{"type":"job","time":"...","previous":"running","job":{"id":14,"state":"passed",...}}
```

`job` and `gate` are as `gate status --json` gives them. A job's event comes before its gates'
while it is unfinished, and after them once it finishes. `--since` and `--running` limit only the first line, which
always lists every queued and running job in scope. `usage` is as `gate status --json` gives it.
Ctrl-C, or closing the pipe, exits 0.

### `gate github-outputs`

| Output | Value |
| --- | --- |
| `<gate>-status` | `verified`, `not-needed` or `required` |
| `<gate>-run` | `true` when `required` |
| `<gate>-verified` | `true` when `verified` |
| `<gate>-key` | the gate's key |
| `<group>-status`, `-run`, `-verified` | `required` if any member is, else `verified` if every member is, else `not-needed` |

A `.` in a name becomes `-`: `lint.check` gives `lint-check-run`. `--full` makes every status
`required`.

`--summary` also writes a markdown table of every gate and group, with its status and, for a
verified gate, the run that recorded it. It goes to `$GITHUB_STEP_SUMMARY`, or stdout when that is
unset.
