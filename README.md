# merryn-github

Merryn's reusable GitHub Actions workflows. Your repository keeps a thin wrapper that names its own values; the
mechanics live here, in one place, so every tenant deploys the same way and a fix lands once.

Merryn is the public name of [Mira](https://github.com/meshent/Mira), the work-coordination engine for fleets of
agents: one queue, atomic pull-and-lease, a live board, and a one-way mirror into a docs repository. A **tenant** is one
hosted instance, described by a bundle (`tenants/<id>.json`) in its host repository.

## `deploy-host.yml` — deploy a tenant host

Ships a tenant's host to its Azure App Service after its tests: reads where the tenant lives from the bundle, signs in
with Azure OIDC (no stored secret), publishes the host, deploys it as a run-from-package zip, then waits for `/health`
to name the new build and for `/tenant` to report `seeded: true`. Put this wrapper in the host repository:

```yaml
# .github/workflows/deploy-host.yml
name: Deploy Merryn host
on:
  push:
    branches: [main]
    paths: ["src/Mira.Host/**", ".github/workflows/deploy-host.yml"]
  workflow_dispatch: {}
concurrency:
  group: deploy-merryn-<id>
  cancel-in-progress: false
permissions:
  id-token: write
  contents: read
  packages: read
jobs:
  deploy:
    uses: meshent/merryn-github/.github/workflows/deploy-host.yml@main
    with:
      bundle: src/Mira.Host/tenants/<id>.json
      project: src/Mira.Host/Mira.Host.csproj
      test-path: Tests/UnitTests/Mira.Host.UnitTests
```

| input | meaning |
|---|---|
| `bundle` | the tenant bundle; `host.subscription`, `host.resourceGroup`, `host.siteName` and `publicUrl` are read from it |
| `project` | the host project to publish |
| `test-path` | test project or solution that gates the deploy; empty skips the gate |
| `dotnet-version` | default `10.0.x` |
| `health-timeout` | seconds, in all, for the new build to answer `/health`; default 900. The zip deploys `--async` (Azure's own start-up poll gave false failures on F1), so this wait is the check; on timeout it prints the last `/health` answer |
| secret `packages-token` | read:packages on the feed that publishes Mira.Core and Mira.Cosmos, when the host repository is outside the org that owns it; otherwise the workflow's own token is enough |

**Identity.** The workflow signs in through the caller repository's variables `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`
and `AZURE_SUBSCRIPTION_ID`, which name an app registration with a federated credential for the repository's deploy
branch and the **Website Contributor** role on the one site. The reference host's `infra/bringup.sh` creates all of
that from the bundle (and the rest of the tenant); an existing tenant adopts the workflow with
`infra/bringup.sh tenants/<id>.json --identity-only --run-deploy`. Two details it handles so you do not have to: the
federated credential is created in both subject forms GitHub presents (`repo:<owner>/<repo>:ref:refs/heads/<branch>` and,
for an org with the customized OIDC subject, `repo:<owner>@<org id>/<repo>@<repo id>:ref:…`), and the role is scoped to
the site, not the subscription. While `AZURE_CLIENT_ID` is unset the deploy job skips, so the wrapper can land first.

The workflow refuses to deploy when the bundle's subscription differs from `AZURE_SUBSCRIPTION_ID`: the identity was
granted in one subscription, and a bundle pointing elsewhere is a mistake, not a request.

## `dotnet-release-train.yml`: one train for every package repository

Builds, tests and publishes every package repository of a tenant in **one build job** (one runner, one `setup-dotnet`,
no NuGet cache carried from an earlier run), between a trusted source job and a trusted release job that hold the tokens and run no
repository code (see "Three jobs, one boundary" below). The order comes from the code, not from a list someone keeps: the
train reads every `.csproj` in the manifest's repositories, and a `PackageReference` to a package that another
manifest repository produces counts as an edge. Repositories are sorted on those edges, then the projects inside each
one. A cycle fails the run and names the cycle.

**Only packages whose project changed are published.** In the owner's words: "We only deploy packages when the
corresponding project has a change. Follow the build process and don't mess it up." A package is in the train when:
- its project changed since its last publication. That means a file under its folder, under a project it references,
  or under a path outside its folder that its `.csproj` names (`../Shared/**/*.cs`, an `Import`). It also means a
  `Directory.Build.props`/`.targets`/`.rsp`, `Directory.Packages.props`, `nuget.config`, `global.json` or
  `.editorconfig` in its folder or any folder above it, or a file one of those MSBuild files `<Import>`s (followed
  through its own imports; an import that starts with a property such as `GetPathOfFileAbove` is not followed, since
  the parent props it names are watched by name);
- a package it depends on is in the train (the dependency's version moves, so its nuspec does too), or it is packed
  with one that is (a `ProjectReference` is packed as a dependency at the train version);
- or it was never published (the org feed has no version of it).

Every other package is **neither packed nor pushed**. Consumers restore it from the feed at the version they already
name, and the train never moves a pin to a version of a package it did not publish.

A package's **last publication** is its repository's latest `train/*` tag. For a repository no train has tagged, it is
the commit that the newest version on the org feed was packed from, which Source Link writes into every nuspec as
`<repository commit="…">`. Files are compared from the merge base (`baseline...ref`), so a train's own pin commit, which
only `main` took, is not mistaken for a change. When the repository never received that commit (the first train's
pin commits for Commerce and Pay were lost with its runner), the train uses `ref` as it stood 30 minutes before that
version's stamp, by first-parent committer date. That margin covers the plan reading the repositories before the stamp.
It can still undercount: a commit committed before the cutoff but fast-forwarded onto `ref` after the stamp keeps its
old date, so it can fall behind the baseline and be treated as already published. Only a repository no train has
tagged uses this fallback, and only until its first `train/*` tag; add an affected package to a train by hand if in
doubt. A feed version that names no commit counts as changed.

A repository is **in the train** when one of its packages is, or when `ref` has commits `main` lacks. A workflow-only
or docs-only change is promoted and tagged with nothing published. A repository with `ref` equal to `main` and no
package change is skipped and reported "unchanged".

**The version is the build's own stamp, read once, on each project's own line.** The train reads the clock once
(UTC) and applies the `Directory.Build.props` formula: build = days since 2020-01-01, revision = half-seconds into
the day. It passes them to every pack as `VersionBuild`/`VersionRevision`, the inputs `Directory.Build.props` already
takes from CI. **Each project declares its own `VersionMajor.VersionMinor`** in its `Directory.Build.props`; the train
never passes or assumes one. **Nothing sets `Version*`, `PackageVersion` or `GITHUB_RUN_NUMBER` by hand.** The
packages in one train share the stamp because it was read once, not because anyone chose a version: a repository on
`0.1` packs `0.1.<build>.<revision>`, one still on `0.0` packs `0.0.<build>.<revision>`, in the same train.

**Each package's train version is evaluated, not built by the train.** Right after the stamp is read, the plan asks
MSBuild what every package in the train packs at, with exactly the properties the pack passes
(`dotnet msbuild <csproj> -p:Branch=main -p:VersionBuild=<b> -p:VersionRevision=<r>
-p:ContinuousIntegrationBuild=true -getProperty:PackageVersion`), NuGet-normalized (a zero revision is dropped:
`0.1.2520.0` is `0.1.2520`). That per-package version is what the train looks for in the local feed, checks in the
nuspec, writes into exact pins (sibling packages and hosts) and compares against the feed. A project whose evaluated
version does not carry the train's build and revision fails its repository with what it evaluated and what was
expected ("did not take the train stamp").

**The train label** is the one name a train still needs: the `version` output, the `train/<label>` tag and the
`[train <label>]` commits. It is **`<highest major.minor>.<build>.<revision>`**, NuGet-normalized, where the highest
major.minor is taken over every package in this train (as each evaluates) **and** the latest `train/*` tag of any
manifest repository. So:
- a train that ships only `0.0` packages, or a mixed `0.0`/`0.1` train, is labelled on `0.1` once any repository is
  tagged on `0.1` (or a `0.1` package ships): a label never sorts below an earlier train's tag, and since the stamp only
  grows, the next label always sorts above this one (`latest_train_tag`, `promote-only`'s "tag before this train");
- a host-only train (nothing ships) reuses the latest `train/*` tag's line;
- a first train with no package and no tag anywhere falls back to `0.0`;
- a manifest whose repositories are all still on `0.0` is labelled exactly as before.

The label and a package's version can differ (a `0.0` package in a train labelled `0.1`). `promote-only` takes the
label as `version` and finds the train's packages on the feed by its stamp (build and revision), whatever line each is
on; "published ahead of this train" also compares stamps, never lines.

Each repository is cloned alone in its own folder, so a project that switches to a sibling checkout when one sits
next to it (a `ProjectReference` conditioned on `Exists('../../<repo>/...')`) builds and packs in the train exactly
as it does on its own.

For each selected repository, bottom-up, the train:
1. Adds a runner-local feed to the repository's `nuget.config`. The edit is never committed, and under
   `packageSourceMapping` each train package id maps to both the local feed and the GitHub source. A downstream
   repository therefore restores the upstream that was packed minutes earlier.
2. Runs the repository's tests from source. It passes `-p:UseProjectReferences=true` when `Directory.Build.targets`
   defines that switch.
3. Packs its packages that are in the train into the local feed, **without** the switch, from a copy of the
   repository taken before anything was built.
4. Checks each package before moving on. Every package must carry its evaluated train version, and every in-train
   dependency in its nuspec must name that dependency's own train version. A package that restored a sibling from
   outside the train fails here.

Only when every selected repository has passed does the train push the packages, in the same order, with
`--skip-duplicate`. It then fast-forwards `main` to `ref` in each repository (a plain push, never forced) and tags
`train/<version>`. The plan step refuses a repository whose `main` is not an ancestor of `ref`, so a train never
publishes something it cannot promote; a dry run promotes nothing, so there it is a warning in the summary instead
and the branch is still built and tested. A failure anywhere publishes nothing. A failure
does not stop the build step: every repository and host that does not depend on the one that failed is still built and
tested, and the step then fails naming every failure and what was not built because of it, so one run reports them all.

**Several repositories at once.** On a runner with eight CPUs or more the build job works on one repository for every four
CPUs (`build-jobs` names another number); on a smaller one, on one after another. Above one:
- A repository waits for the *packages* of what it depends on, not for their tests. A host waits for every repository's
  packages. Packages are built first, then hosts (their tests take longest), then the packages' own tests.
- Nothing is published until every test has passed, exactly as before. A repository that fails while one it needs also fails
  is listed as blocked by it, so one cause makes one ticket.
- The log mixes the repositories' output, so every line starts with `[<repository>]`.

Put the wrapper in the tenant's aggregator repository (meshNet for meshNet). It has **no schedule**: a release is
proposed (when its planned group of work is done, or after a few days of accumulated work) and is dispatched live
only on the owner's yes. A hotfix train is the same dispatch.

```yaml
# .github/workflows/release-train.yml
name: Release train
on:
  workflow_dispatch:                # never a schedule: each release runs on the owner's yes
    inputs:
      dry-run: { type: boolean, default: true }
      split: { type: string, default: "", description: "Branch to split this release off the ref, e.g. release-2026-01-31" }
      override: { type: boolean, default: false, description: "Run even at ACTIONS_BUDGET_STATE=hard (hotfix)" }
permissions:
  contents: read
jobs:
  train:
    # packages: read is the build job's only package authority (coordinator:C155): it restores the org's private
    # packages with the run's own GITHUB_TOKEN, never with a secret. A reusable workflow cannot raise what the caller grants:
    # without it the run fails at startup with "nested job 'train' is requesting 'packages: read', but is only allowed
    # 'packages: none'".
    permissions:
      contents: read
      packages: read
    uses: meshent/merryn-github/.github/workflows/dotnet-release-train.yml@main
    with:
      manifest: release-train.json
      dry-run: ${{ inputs.dry-run }}
      split: ${{ inputs.split }}
      override: ${{ inputs.override }}
    secrets:
      repos-token: ${{ secrets.MESHENT_CI_PAT }}
      packages-token: ${{ secrets.MESHENT_CI_PAT }}
```

**Three jobs, one boundary (coordinator:C155).** The train used to be one job that ran every repository's build code
(MSBuild targets, tests, npm scripts) and then pushed with the org token from those same checkouts, so build code could
rewrite a checkout's `.git/config` (`url.<x>.insteadOf`, a `pushurl`, `http.*`, `credential.*`) and have the token sent
anywhere. It is now:

- **`source`** (trusted, `repos-token`): validates the manifest (its `org` must be the caller's own organization, every
  name a plain repository name; those `<server>/<org>/<repo>.git` URLs are the only destinations any token-carrying git
  command may name), cuts the split, fetches each repository into a bare repository of its own, resolves the immutable
  shas and reads the stamp, and hands the build job one git bundle per repository, sealed: the archive's SHA-256 and the
  record of every sha and the stamp are its job outputs. It archives each riding frontend for its gate, with its digest.
  It runs no file of any repository.
- **`train`** (the build: **no secret**; its own `GITHUB_TOKEN` with `contents: read` and `packages: read`): checks the
  handoff's digest, then plans, builds, tests and packs from the bundles, and for `promote-only` discovers each
  repository's package ids. Everything that executes repository code runs here. Its output (`plan.json`, the local feed,
  `discovery.json`) leaves as one sealed archive whose SHA-256 is its job output.
- **`release`** (trusted, both tokens): takes that archive only when its digest matches, and as data. `verify` checks it
  against the source record (run, ref, stamp, every base sha) and the package registry, validates and stages every
  package (file name, nuspec id and version, the stamp, in-train dependencies, the label), then fetches each selected
  repository fresh by URL and rebuilds the train's own commits there (train commits are dated at the stamp, so the same
  change on the same parent is the same commit), and requires each to be the commit the build packed and tested.
  `publish` pushes only what it staged, from an empty folder; `promote` and `promote-only` push only from its own
  repositories. Every token-carrying git command runs with no system or global config, from a repository whose
  `.git/config` holds nothing but what `git init` wrote (`check_clean_git`), to exactly one approved URL. A trusted job
  refuses to run any `dotnet` command but `dotnet nuget push`. A dry run verifies too and pushes nothing (but the
  record of passed tests, with `reuse-tests`).

**Reused test results** (`reuse-tests`, coordinator:C288). Tests are nearly all of a train's time (61 of the build
job's 67 minutes in a meshNet dry run), and a re-dispatch after a fix, or the live run after a green dry run, meets
mostly the same sources. With the input on, a repository's tests are not run again when a run at most 72 hours old
passed them with the same:
- commit, `main` and latest `train/*` tag, for the repository and every manifest repository it depends on, directly or
  not;
- packages in the train, and published versions of the ones that are not;
- manifest entry, train script, runner label, operating system, .NET SDKs and runtimes.

Only that result is carried. Every run still plans, builds and packs everything itself, a host is still compiled against
what the run packed, and `release` still takes packages from no build but its own run's. A run records what passed even
when the train failed, so after a fix only what the fix reaches is tested again. Tests that fail drop an earlier pass on
the same inputs. A dry run with `ref-overrides` may reuse results but records no pass, since it runs code that may never
ship.

The record is one file on `refs/train-tests/results` in the calling repository, which must be in the manifest. Only
`release` writes it, on a dry run too, with a MAC keyed by the repos token. The build job and the frontend gates hold no
token, and a record that does not verify is ignored. `verify` reads the record again and refuses a build that reuses a
result the record does not hold for exactly those inputs, or that reports no passed tests. A new repos token starts the
record afresh. The MAC shows who wrote a record, not that it is the latest: someone who can push could put back an
earlier one, and a run cancelled before `release` ran drops no pass. Both last at most the 72 hours. What a match cannot
see is a third-party package on a floating version or a test that depends on the date, hence the 72 hours. One trust
carries over too: a result is the build job's word, as it always was for its own run, so code that falsified a result is
believed until the inputs change or the 72 hours pass. The summary names the run each reused result came from. `retest`
runs every test and records the outcome.

A frontend's gate is carried the same way, on `refs/train-tests/gates`: when it passed on the same commit, with the same
manifest entry, train script, runner label and default Node version, at most 72 hours ago, `source` leaves it out of the
matrix and the frontend still rides. So the live run after a green dry run waits for no gate. The `record-gates` job writes
that record: it holds the repos token, runs only the train script, and takes nothing a gate job wrote (which gates ran is
`source`'s output, whether all passed is GitHub's job result). If any gate failed, the ones that ran lose their earlier
pass. For a gate that passed it also pushes `refs/train-gates/<sha>` to the frontend's repository, so that repository's own
workflow can skip the same suite on the push that promotes that commit. Only someone who can already push to the
repository can write that ref. A mark has no age: it stands for that one commit until a later run gates the commit again
and fails, which removes it even when the record cannot be written. A mark says only that the manifest's gate passed, so
a repository that skips its suite on one needs a gate at least as strict as that suite, a refusal of skipped tests
included, before its marks are written.

**The API check** (`api-check`). A train builds the packages and hosts that use a changed package, so a break shows there. A
run that publishes one repository on its own builds none of them. With the input on, the build job compares each package it
packed with that package's newest version on the feed, using Microsoft's `Microsoft.DotNet.ApiCompat.Tool` on the two
`.nupkg` files. A removed or changed public member, a member added to an interface, or a dropped target framework fails the
repository, and nothing is published. No project opts in or names a baseline.

A break that is meant is listed in a `CompatibilitySuppressions.xml` beside the project's `.csproj` (`apicompat package
<new> --baseline-package <old> --generate-suppression-file` writes it). It is then accepted, and the run's summary names
it. The check does not see a change in behavior, in stored data, or a new interface member whose default body throws. Its result
is the build job's word, like a test's.

**Package ownership.** A package is published only from the repository that owns it: the one GitHub Packages links it
to. A package the registry has never seen (its first train) or holds unlinked needs the caller's exact declaration in
the manifest, `"package-owners": { "<package id>": "<repo>" }`; a declaration never overrides a registry link.

Serialization moved with the split: the `release-train-<project>` concurrency group is the whole workflow's, so a
second run cannot read the heads between this run's build and its promotion. A caller must not put its call of this
workflow in a group of the same name.

While `dry-run` is true (the default until the first real train), the run stops after packing. It uploads the local
feed as the artifact `release-train-<version>` and publishes and promotes nothing. Rehearse a proposal with a dry run,
then dispatch it with `dry-run: false` once the owner says yes.

| input | meaning |
|---|---|
| `manifest` | path to the manifest in the calling repository; default `release-train.json` |
| `ref` | the branch the train assembles from in every manifest repository; default `release`. A repository without it fails the run |
| `ref-overrides` | dry runs only: `repo=ref` entries, one per line or comma-separated, taken at that branch instead of `ref`, so a lane branch can ride a rehearsal before it merges (`meshNet.Pay=wip/pay`). Conflicting refs for the same repository fail before checkout or deletion of existing work; identical repeated assignments are accepted. A live train with any override refuses to start, and a name that is not in the manifest fails the plan |
| `split` | a branch name that cuts this release off `ref`. Before the plan, every manifest repository (hosts too) that has no branch of that name gets one at `ref`'s tip; a repository that already has it is left exactly as it is. The train then assembles from the split branch and a live train promotes it, so lanes keep merging into `ref` while the release is settled: a fix for the release merges into the split branch (and into `ref`), and a second dispatch with the same `split` continues the same release without picking up anything merged into `ref` since. A dry run splits too (a branch is created; nothing is published and neither `ref` nor main moves). Refused: `main`, `ref` itself, a name git cannot keep beside `ref` (`release/1` beside `release`; use `release-2026-01-31`), and a repository that has neither branch (nothing is created). After a live split train, main is ahead of `ref` by the train's own commits, which the next train from `ref` reconciles; a fix that was merged only into the split branch must be merged into `ref` first, and that train says so |
| `runner` | the runner label the train job runs on; default `ubuntu-latest`. The host test suites are CPU-bound (the plan logs the runner's CPU count), so a larger runner shortens the train roughly in proportion to its cores |
| `build-jobs` | how many repositories the train job builds and tests at once; default `0`, one for every four CPUs of the runner (a container's CPU quota counts), at least one |
| `control-runner` | the runner label every other job runs on (merryn-gate, source, release, frontend-gates, merryn-report); default `ubuntu-latest`. Source and release hold the tokens, so name only an ephemeral runner: GitHub-hosted, or one that gives each job a fresh container or VM (coordinator:C155) |
| `dry-run` | build, test and pack only, then upload the local feed; default `true` |
| `reuse-tests` | do not run a repository's tests again when an earlier run passed them on the same inputs (see "Reused test results" above); default `false` |
| `retest` | with `reuse-tests`, run every test in this run anyway and record the results; default `false` |
| `api-check` | compare every package this run packs with its newest published version, and fail the build on a breaking change (see "The API check" below); default `false` |
| `expected-heads` | `repo=sha` entries (full commit ids): the run fails before the build unless each named repository's ref is at that commit. For a caller whose owner approved exact commits; default none |
| `override` | run even when the org variable `ACTIONS_BUDGET_STATE` is `hard`. The train runs at `soft`; at `hard` only an override runs |
| `dotnet-version` | default `10.0.x` |
| secret `repos-token` | the source job reads every manifest repository with it; on a live train the release job also pushes `main` and `train/*` tags. Never reaches the build job |
| secret `packages-token` | the release job reads the package registry and the feed with it, and on a live train pushes the packages (`write:packages`). Never reaches the build job, which restores with the run's own `GITHUB_TOKEN` (the caller grants `packages: read`; each private package must grant the caller repository read access in its "Manage Actions access") |
| secret `dispatch-token` | accepted and unused: the caller deploys, once, from `hosts-promoted` |
| secrets `merryn-url`, `merryn-token` | when set, a live train that published and promoted POSTs its release record (version, repos with their commits and the item keys found in their commit messages since the last tag, packages, run URL) to `merryn-url` with the token as a bearer. A failed POST warns and never fails a published train |
| `merryn-api`, `merryn-project`, `merryn-train`, `merryn-dispatch`, `require-merryn-train` | the train manager's gate (below): `dispatch_train` passes `merryn-api`, `merryn-train` and `merryn-dispatch`; no secret. `merryn-project` names the concurrency group (`release-train-<project>`, the repository owner when empty) |
| output `version` | the train version, which is also the `train/<version>` tag |
| input `node-version` | the Node.js version the manifest's frontends' gates run on (default `22`) |
| output `frontends-ready` | `repo=sha` entries, comma-separated: the manifest's `frontends` this live train selected, at the sha the plan archived for their gate. Set only when every gate passed in the `frontend-gates` job and the promote step promoted every repository and host it selected (empty on a dry run, when no frontend rode, when a gate failed, and when anything stranded). The caller's cue to promote them after its deploy: call this workflow again with `promote-only` set to it, `version` to the train version and `dry-run: false` (see the frontends paragraph below) |
| output `hosts-promoted` | the hosts whose `main` this run moved, comma-separated; empty when none moved and on a dry run. Set even when the promote step fails on a stranded repository, for the hosts that did move. The caller's cue to start one deploy for the whole train: a job with `needs: train` and `if: ${{ !cancelled() && needs.train.outputs.hosts-promoted != '' }}` |
| output `published-packages` | the name of this run's artifact holding exactly the packages a live train pushed to its feed; empty on a dry run, when nothing shipped, when the publish failed and when the artifact could not be stored. A caller that also publishes some of them elsewhere (nuget.org through Trusted Publishing) downloads it in its own job with `id-token: write`, so this workflow never asks callers for an OIDC grant |

**The manifest.** Repositories only. The order is computed, so list them in any order:

```json
{
  "org": "meshent",
  "repos": [
    "meshNet.Common",
    "meshNet.Common.Azure",
    { "repo": "meshNet.Users", "solution": "meshNet.Users.slnx", "test-args": "--filter Category!=Integration" },
    { "repo": "meshNet.External.Carriers", "test": false }
  ],
  "hosts": [
    { "repo": "meshNet", "build": "meshNet.Api.slnx", "solution": "meshNet.Tests.slnx", "deploy": "dispatch-deploy" }
  ],
  "frontends": [
    { "repo": "meshNet.Web.Vocab", "gate": ["npm ci", "node --test test/*.test.mjs", "npm run build"] }
  ]
}
```

A repository entry is a name, or an object with `repo` plus any of three optional fields:
- `solution`: the solution to test. By default the train uses the single `*.slnx`/`*.sln` at the root, then
  `<repo>.slnx`.
- `test-env`: variables passed to `dotnet test`, for the acknowledgements a suite expects from a runner (a Cosmos
  integration suite's `COSMOS_EMULATOR_OPTIONAL=1` where the train has no emulator). A top-level `test-env` applies to
  every repository; a repository's own entries overlay it.
- `test-args`: extra arguments for `dotnet test`.
- `test: false`: skip the tests. Use it only for a repository with none.

A project is packable unless it evaluates `IsPackable` false or is a test project (`IsTestProject`, or it references
`Microsoft.NET.Test.Sdk`). Its id is its `PackageId`.

A `hosts` entry is a name, or an object with `repo` plus `build` (what to build, e.g. the deployable hosts' solution),
`solution` (what to test; default as for a repository), `test`, `test-args` and `test-env` as above; `deploy` and
`pins` are kept for the record. A host is in the train when its ref has commits `main` lacks or a package one of its
projects references is in the train. It is built after every package repository, with its exact pins resolved as a
package's are (the train version for an in-train package, else that package's newest published release), then its
`build` target is built and its `solution` tested against packages only. It is never packed or published. A host
failure fails the train before publish. On a live train its pin commit and `main` move like a repository's, after the
repositories. The train deploys nothing: it names the hosts whose `main` moved in `hosts-promoted`, and the caller
starts one deploy for the whole train after the last host moved. A host's own `main` push workflow should not deploy
as well (with two hosts that was two full deploys per train, the first racing the second host's push). A host without the `ref` branch fails the
plan, as a repository does.

A `frontends` entry is a name, or an object with `repo` plus `gate`: the commands its own CI runs, in order, each
through `bash` in the frontend's tree (so `test/*.test.mjs` expands). The default gate is `npm ci`, `npm test`,
`npm run build`. `shards` (default 1, at most 20) splits a slow gate over that many runners at once: each runs the whole
gate with `GATE_SHARD` set to its part, `1/4` to `4/4`, and at least one command must use it (Node's test runner takes it
as `--test-shard=$GATE_SHARD`). All parts must pass. A frontend is a static web client that deploys on a push to its own `main`: it has no `.csproj` the
train reads, so it never owns or consumes a package. It is in the train when its ref has commits `main` lacks. While
`main` has commits the ref lacks (a hand promotion through a merge PR leaves one: merge `main` into the ref once) the
train leaves the frontend out with a warning, dry run or live, and everything else still ships: a frontend publishes
nothing and nothing depends on it. No train job runs a frontend's gate, because the gate runs the repository's
scripts and every npm dependency's install script: the source job archives each riding frontend at its sha (the
archive's SHA-256 goes in its matrix row), and the `frontend-gates` job (one runner per frontend, `permissions: {}`, no
secret) checks that digest and runs the gate on that archive, on a dry run too, with Node from the frontend's `.nvmrc` when it has one (else
`node-version`), and adds a passed or failed line to the run summary. The train does **not** promote a frontend either: `frontends-ready`
names them, at the archived sha, only when every gate passed and the train promoted every repository and host it
selected. The gates are all or nothing: one failed gate holds back every frontend of that train, while the API it already
promoted stays deployed (the summary says so). The caller promotes them after its deploy has finished, so a client never
reaches `main` ahead of the API it calls. When the caller's deploy only dispatches another repository's deploy, put a job
between them that waits for that run (meshNet's `await-deploy` does) and make `frontends` need it:

```yaml
  frontends:
    needs: [train, deploy]
    if: ${{ !cancelled() && needs.train.result == 'success' && needs.train.outputs.frontends-ready != '' && (needs.deploy.result == 'success' || needs.deploy.result == 'skipped') }}
    uses: meshent/merryn-github/.github/workflows/dotnet-release-train.yml@main
    with:
      manifest: release-train.json
      dry-run: false
      ref: ${{ inputs.ref || 'release' }}          # the same ref, split and override the train ran with:
      split: ${{ inputs.split || '' }}             # promote-only checks each sha against that ref
      override: ${{ inputs.override || false }}    # and skips under a hard budget without it
      promote-only: ${{ needs.train.outputs.frontends-ready }}
      version: ${{ needs.train.outputs.version }}
    secrets:
      repos-token: ${{ secrets.CI_PAT }}
      packages-token: ${{ secrets.CI_PAT }}
```

No train uses a NuGet cache, with or without frontends: the build runs repository code and the gates run untrusted npm
code, both in the caller's cache scope, and a package either could plant there would run its build targets in the next
train. Every train restores its packages from the feeds.
With frontends, the same holds for every other workflow in the caller repository. A gate can plant an entry under any key, including an
exact key it can compute from the repository's project files, so a tenant with frontends runs no NuGet cache there at
all: call `dotnet-validate.yml` with `nuget-cache: false`, and use no `actions/cache` (or `setup-*` `cache:` input)
for packages in its own workflows. When a tenant removes its last frontend, delete every `nuget-*` cache entry in the
caller repository before turning caches back on (`gh cache delete --all` there).

That second call is the promote-only mode with frontends only (promote-only refuses a call that names a frontend beside
a repository or host): it re-checks each sha against the ref and `main`, fast-forwards `main` and tags
`train/<version>`, and publishes nothing. It queues in the train's concurrency group, which keeps one pending run: a
train dispatched while it waits replaces it, and the run then shows the frontends job cancelled; finish it with
promote-only and that run's `frontends-ready`. The run summary (and so a dry run's proposal)
lists every frontend with why it rides and the item keys in its commits `main` lacks (what would reach `main`), and the
gate jobs add their results to it.

**Done** means the run is green. On a live train that also means the summary lists every package at the one stamp
(each on its project's line) and every selected repository promoted. The tag `train/<version>` exists in each one, and its `main` equals `ref`.

The whole workflow is in one concurrency group per project (`release-train-<merryn-project>`, per organization when
the caller names no project), with `cancel-in-progress: false`: a killed publish would strand half a train on the feed,
and a second dispatch waits for the first instead of racing it.

**The train manager's gate.** Each project has at most one active train in Merryn, held by exactly one session, and only
the holder dispatches it: Merryn's `dispatch_train` issues a one-time token and answers the inputs `merryn-train`
(the train's key) and `merryn-dispatch` (the token). The first job, `merryn-gate`, runs whenever the caller sets
`require-merryn-train` or names a train. It POSTs `<merryn-api>/train-runs/<train>/verify` with the token, this run's id,
dry-run and split. There is no bearer token: the one-time dispatch token is the proof, and `merryn-api` comes from the
dispatch too, so the calling repository keeps no Merryn secret or setting (the train is managed through Merryn's MCP). Anything but 200 fails the run before the train
job starts, with Merryn's reason, which names the holder. For a live run Merryn also answers the heads the owner
approved; the gate reads each repository's split (else `ref`) with `git ls-remote` and fails when any head moved, since
a moved head voids the approval. A token is valid for one run only. The last job, `merryn-report`, POSTs the train job's
conclusion to `<merryn-api>/train-runs/<train>/report` (best effort; the holder can record it with `record_train_run`).
When the build job failed, a second POST, from a step that cannot fail the job, repeats the conclusion with `failures`: each failing test class, and each
compiler or restore error code per project, at most 10 a repository and 40 a run, read from the commands' output. Merryn
files one blocker ticket for each, or finds the one this train already has. The build job ran the repositories' code, so its
list is data: `merryn-report` keeps only entries that name a repository the source job recorded and have the expected shape.
A failure outside the build job (a release check, a frontend gate) still sends the conclusion only.
A caller that sets neither input runs as before. `tests/release-train/test_merryn_gate.py` tests the gate script
(extracted from the workflow) against a fake Merryn, and the job wiring. The script lives inside the workflow file, so a pinned tag pins the logic too.
`tests/release-train/test_train.py` extracts it from there and tests it: run it with Python 3 and PyYAML, and add
`TRAIN_DOTNET=1` to also run the end-to-end cases on throwaway git repositories.

**Exact pins.** A repository that pins an in-train package to an exact version (`Version="0.0.2460.13471"`, the
"tracked, never discovered" convention) is handled by the train: before packing, every such pin on a package this
train produces moves to that package's own train version (its line, the train's stamp), so the packed nuspec names
the version being published; a float
(`Version="*"`) is left alone and resolves through the local feed. On a live train the pin edit is committed on top of
the ref and pushed to the ref and to `main` with the promote; a dry run keeps it in the runner's copy. Inside a
repository the train packs first and tests after, so a bumped pin restores the sibling packed moments earlier;
publishing stays gated on the tests. The run summary lists every pin the train moved.

## `dotnet-validate.yml`: the one opt-in PR job

PRs run nothing by default. A PR labelled `ci:validate` runs this workflow once, in one job:
1. Checkout, and a restore through the NuGet cache.
2. A `dotnet pack` of every packable project into a throwaway folder. This proves the nuspecs and publishes nothing.
3. The repository's tests from source.

The pack runs first, on the untouched tree, because a tree built with the source-graph switch must never be packed.
The tests still run when the pack fails, so a single run reports both.

The job also runs on `workflow_dispatch`. On a `labeled` event it starts only when *that* label was added, and a
newer push to the PR cancels the run in progress. It skips while `ACTIONS_BUDGET_STATE` is `soft` or `hard`, because
PR validation is the first thing to stop.

```yaml
# .github/workflows/validate.yml
name: Validate
on:
  pull_request:
    types: [opened, synchronize, reopened, labeled, ready_for_review]
  workflow_dispatch: {}
permissions:
  contents: read
  packages: read
jobs:
  validate:
    uses: meshent/merryn-github/.github/workflows/dotnet-validate.yml@main
```

| input | meaning |
|---|---|
| `solution` | solution or project to pack and test; empty finds the one `*.slnx`/`*.sln` at the root |
| `source-graph` | `auto` (default) passes `-p:UseProjectReferences=true` when `Directory.Build.targets` defines it; `true` or `false` forces it |
| `test-args` | extra arguments for `dotnet test` |
| `label` | the label that opts a PR in; default `ci:validate`. Empty runs on every PR event the wrapper subscribes to |
| `dotnet-version` | default `10.0.x` |
| `nuget-cache` | restore and save `~/.nuget/packages` through the Actions cache (exact key, never a prefix); default `true`. Pass `false` in a repository whose release train has frontends: their gates run untrusted npm code in its cache scope |
| secret `packages-token` | `read:packages` on the org feed. Optional: the fallback is the workflow's own token, which reads an org package only when that package grants the calling repository access (package settings › Manage Actions access). Pass one (e.g. `secrets.MESHENT_CI_PAT`) when it does not |

`dotnet-validate.yml` caches `~/.nuget/packages` with `actions/cache`, keyed exactly on the project files, never restored
by prefix, and skips it with `nuget-cache: false` (see the release train's frontends). The release train caches no
packages. Neither uses `setup-dotnet`'s `cache: true`, which needs `packages.lock.json`, and a lock file pins every `Version="*"` float
to whatever it resolved last time.

## `actions-budget-gate.yml` — observe the Actions allowance

One short job reads the current UTC month's organization usage, writes `ACTIONS_BUDGET_STATE`
(`ok`, `soft`, `hard`) and `ACTIONS_BUDGET_USED_PERCENT`, and optionally reports state changes to Merryn.
It must run even at `hard`, so the following month can reopen the gate. It never changes GitHub's spending limit.

```yaml
jobs:
  budget:
    uses: meshent/merryn-github/.github/workflows/actions-budget-gate.yml@main
    with:
      org: meshent
      merryn-api-url: https://meshnet.merryn.dev/api/v1
    secrets:
      billing-token: ${{ secrets.MESHENT_BILLING_PAT }}
      merryn-token: ${{ secrets.MERRYN_TOKEN }}
```

| input | meaning |
|---|---|
| `org` | required organization name |
| `soft-percent`, `hard-percent` | defaults 70 and 90; require `0 < soft < hard <= 100`; boundaries are inclusive |
| `included-minutes` | default 0 reads the org's Free/Team/Enterprise plan (2,000/3,000/50,000); supply a positive allowance for other plans |
| `dry-run` | default false; true reports outputs without writing variables or sending notifications |
| `merryn-api-url` | optional HTTPS REST base, e.g. `https://meshnet.merryn.dev/api/v1`; use a token scoped to the intended project |
| `merryn-domain` | defaults `coordinator`; journal receives the state-change note, and a hard state files an owner question |
| secret `billing-token` | required: billing-read and organization-variable-write access |
| secret `merryn-token` | optional together with URL: bearer token with `work` access to the intended project |

The billing token needs fine-grained organization **Administration: read** and **Variables: write** permissions;
a classic PAT needs `admin:org` (and `repo` for private repositories). Confirm the credential can read usage and
create/update org variables before activation. The workflow's own `GITHUB_TOKEN` cannot replace it.
[Billing API](https://docs.github.com/en/rest/billing/usage),
[variable permissions](https://docs.github.com/en/rest/actions/variables).

Enhanced billing returns physical runner quantities by SKU. This implementation applies the approved release
plan's standard allowance multipliers (Linux 1, Windows 2, macOS 10) once; storage and other products are excluded.
It refuses unknown runner SKUs rather than guessing their allowance contribution. The legacy endpoint's
`total_minutes_used` is already weighted and is not multiplied again; fallback occurs only for 404/410, never a
credential error or server failure. The legacy endpoint currently returns 410 for meshent. Missing data, invalid
quantities, and a mismatched month fail without resetting the saved gate. Review accounting before enabling it
for other runner SKUs or a customized plan; these multipliers are not the current per-minute dollar prices.

On a notification failure, `ACTIONS_BUDGET_NOTIFIED_STATE` remains owed, so the next observation retries even
when the gate state was already saved. Optional alerts need both URL and token. No secrets or response bodies
are logged. Outputs `state` and `used-percent` are available to the caller; use `needs.budget.outputs.state` to
gate later jobs in that same run, since `vars` is evaluated before the observer updates the org variable.

Other workflows add a job condition (the budget observer itself is exempt):

```yaml
if: ${{ vars.ACTIONS_BUDGET_STATE != 'hard' }}
# PR validation also requires vars.ACTIONS_BUDGET_STATE != 'soft'.
```

The train's explicit override and the small daily wrapper are separate caller work. A normal observe can change
all adopting workflows' eligibility; test `dry-run: true` first. Test forced thresholds with the deterministic API
fixtures (`node --test test/actions-budget-gate.test.mjs`), rather than setting the production org to hard as a test.
“Done” requires a real authorized observation updating variables plus the wrapper/enforcement adoption; a
source-only PR does not prove activation. The approved approximately $20 spending limit is an owner billing
setting and is not changed by this workflow.

## Versioning

Reference `@main` for the current contract, or pin a tag. Inputs are only ever added; a renamed or removed input is a
new major tag.
