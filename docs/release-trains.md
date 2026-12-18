# Release trains and an Actions budget for meshNet (and the other Merryn tenants)

*Plan, 2026-10-08. Status: proposed. Filed as work: meshNet board FEAT-0147 (coordinator:C26 Phase 0, C27 Phase 1a,
C28 Phase 1b, C29 Phase 2a, C30 Phase 2b) and the owner question
`q-coordinator-release-trains-accept-the-five-recommended-setti`; Mira board FEAT-0148 (the Merryn half). The
mechanics land here, in merryn-github, as reusable workflows; each tenant keeps a thin wrapper and a manifest.*

## Why

The meshent org spent a month of GitHub Actions minutes in a week and is locked out again
(coordinator:C25, 2026-10-08: "recent account payments have failed or your spending limit needs to be increased").
meshNet main d342cc1 is merged and not deployed; every package publish in the org is stopped with it. This is the third
lockout recorded on the board (2026-07-24 note in q-common-merge-and-fixup, 2026-09-02 in the system domain, 2026-10-08).

The run history explains the burn. Every number below is from the Actions API on 2026-10-08.

| what | evidence | cost shape |
|---|---|---|
| CI on every push to every branch | meshNet.Common `Test meshNet.Common (source graph)` ran **50 times on 2026-10-02 alone**, all on `wip/common`, about 1.5 min each. meshNet `Build meshNet.Api` runs on every push to every branch, and again on `pull_request` for the same commit (every `claude/*` commit in the last day ran twice). | Agent lanes push many times an hour. Each push is a billed job, and each job is **rounded up to a whole minute**. |
| Per-package fan-out | Common's publish workflow is `test` + `changes` + up to **16 calls** of the shared `dotnet-publish.yml`, and each call is itself two jobs (`changes`, build). A PR that touches a shared build file starts ~34 jobs. The same fan-out runs twice: on the PR and again on the push to main. | 34 jobs at 1 minute minimum each, every one paying `setup-dotnet` and a cold restore. |
| 20 repositories | Every domain repo has the same pair of workflows. Hosts add build, test and deploy. | The pattern above, times twenty. |
| Bills by job, not by run | GitHub rounds **each job** up to the nearest minute; a 5-second `changes` job costs the same as a 59-second one. | Fan-out is the multiplier, duration is not. |

Included minutes are 2,000/month on Free and 3,000/month on Team (Linux, private repos; Windows 2x, macOS 10x). At one
rounded minute per job, 2,000 minutes is roughly 2,000 jobs a month, or ~65 a day. Fourteen autonomous lanes plus the
Common fan-out clear that in days. The remedy is structural: fewer jobs, not shorter ones.

## The model

The host repo already uses it (meshNet `ci.yml`: `feature → release → main → PRODUCTION`). This plan generalises that
branch model to every repo and adds the one piece that is missing: a single orchestrated publish across repos.

```
wip/<domain>  --PR-->  release  --(train, on cadence)-->  main  --> packages published, hosts deployed
   no CI              no CI by default (opt-in label)     ONE workflow run per train, for the whole org
```

### 1. Branches

- Every repo gets a long-lived **`release`** branch (rolling, not dated). PRs target `release`, never `main`. Small PRs
  stay small, so an item still maps to its PR and its review, and Mira's correlation still sees each merge.
- **`main` is written only by the train.** Branch protection: no direct pushes, PRs only from `release`, merged by the
  train identity. `release` takes PRs from `wip/*` and `feature/*`; the review gate stays what it is today (Step D).
- Lane charters change one word: "branch pushes never publish" becomes "branch pushes never run CI". Lanes already
  run the suite locally before pushing; that stays the gate for a wip branch.
- After a train, `main == release` (fast-forward), tagged `train/<id>` in every repo it touched.

Why rolling rather than dated branches: twenty repos times a new branch twice a week is churn with no information in it.
The train tag carries the date; the `release` branch is just "what ships next".

### 2. CI on PRs: off by default, on by request

Matthew's rule as stated: merging to `release` does not trigger workflows, only `main` does. Adopted, with one valve:

- Workflows keep a `pull_request` trigger **filtered on a label** (`ci:validate`), and a `ready_for_review` type if we
  want it. Unlabelled PRs and drafts cost nothing. Adding the label runs one job (see 4) once, cancels any previous run
  for the same PR (`concurrency: cancel-in-progress: true`).
- The train is the real gate (it tests every repo once, from source). A red train is fixed by a PR into `release` and a
  re-run, which costs one train run instead of N PR runs.
- Trade-off to accept: a bad PR is found at train time, not at PR time. The valve is for the PRs where that is too late
  (a Common seam change, a packaging edit). If this turns out to be too tight, the fallback is "one validation job on
  `ready_for_review` for every PR", still a fraction of today.

### 3. The train: one run, every repo, dependency order

A reusable workflow here, `dotnet-release-train.yml`, called by one wrapper in the tenant's aggregator repo
(meshNet for meshNet; Mira for Mira). **Dispatched, never scheduled** (owner, 2026-10-11, "Keep proposals"): each
release is proposed, with its repositories and what ships, when its planned group of work is done or after four or more
days of accumulated work, and it runs live only on the owner's yes. A hotfix train is the same dispatch. **One job**, so one runner, one `setup-dotnet`, one warm NuGet cache, no per-job rounding.

Inputs: a manifest of repositories and hosts (below), a token that can read every repo and write packages
(`MESHENT_CI_PAT` already exists for this), and the dispatch-deploy secret for hosts.

Phases, in the one job:

1. **Assemble.** Check out every manifest repo at `release`. Read every `.csproj`: a `PackageReference` whose id is a
   `PackageId` of another manifest repo is an edge. Topologically sort the repos (and the projects inside a repo; Common
   has nine chained edges today that `needs:` lists encode by hand). Fail loudly on a cycle.
2. **Select, per package** (coordinator:C47, the owner's correction on Release 1: "We only deploy packages when the
   corresponding project has a change"). A package is in the train when its project changed since its last publication,
   when a package it depends on is in the train, or when it was never published. The project includes its folder, the
   projects it references, the outside paths its `.csproj` names, and the `Directory.Build.*`, `Directory.Packages.props`,
   `nuget.config` and `global.json` files above it. Its last publication is the repo's latest `train/*` tag. With no
   tag, it is the commit that the newest feed version's nuspec names (`<repository commit>`). If the repo never
   received that commit, it is the ref 30 minutes before that version's stamp. Every other package is neither packed
   nor pushed; an exact pin on it moves only forward, to its newest published release (6). A repo is in the train when one of its packages is, or when
   `release` has commits `main` lacks (promoted and tagged, nothing published). The first live train's Phase 1 rule
   (a selected repo republishes all of its packages) published all 96 packages of 18 repos, 15 of them unchanged.
   That is what this replaces.
3. **Stamp.** The clock is read once, the way `Directory.Build.props` already reads it (it accepts
   `VersionBuild`/`VersionRevision` from CI by design). Every package that ships in a train carries that
   `<days>.<halfsecs>` as its build and revision, on the `VersionMajor.VersionMinor` its own `Directory.Build.props`
   declares (the owner's rule: the project dictates its line, the train only stamps the clock). The plan evaluates
   each package's version with MSBuild under the pack's properties and uses that per package for the feed lookup, the
   nuspec check, exact pins and the feed comparisons. The train id (label) is `<highest major.minor>.<days>.<halfsecs>`,
   the highest line among the train's packages and the latest `train/*` tag (a host-only train reuses the tag's; with
   neither, `0.0`), so it never sorts below an earlier train. Nothing sets `Version*`, `PackageVersion` or
   `GITHUB_RUN_NUMBER` by hand: it is the existing stamp taken once instead of once per pack. A proposal says it this way and never says "one
   version for N packages".
4. **Build and pack, bottom-up, into a local feed.** For each repo in order: `dotnet restore` with the local feed folder
   as an extra source (so a downstream resolves the upstream that was packed a minute ago, not the one on the public
   feed), run the repo's test gate from source (`-p:UseProjectReferences=true` where the repo has the switch; a plain
   `dotnet test` otherwise), then `dotnet pack` **without** the switch into the local feed. The nuspec records the
   sibling version it actually restored, which is that sibling's train version. Nothing has left the runner yet.
5. **Publish.** Only when every selected repo built and passed: `dotnet nuget push` each package to GitHub Packages, in
   the same order. A failure anywhere in 4 publishes nothing, so the feed is never half a train.
6. **Pin.** Consumers that pin exact versions get their `PackageReference` bumped to the package's train version by the
   train (the one place that knows it), committed to `release` and `main` as `[train <id>] pin meshNet.* to <version>`
   (one `… to <version>` group per line when a train mixes lines). This is how
   the standing request for exact pins instead of `Version="*"` becomes sustainable: the train does the bump, not a
   person, and a host never again fails to compile against a float that moved under it (coordinator:C3, C6, P46).
   Repos still on floats need no pin step. **Owner decision** (filed): move consumers to exact pins now that the train
   can maintain them, or keep floats.
   **Pins on packages outside the train: merge order** (coordinator:C44, C47; owner 2026-10-15: "things should
   execute in merge order so dependencies should always work"). Packages are packed in dependency order, and every
   package packs against what was merged and published ahead of it. An exact pin on a manifest package this train does
   not publish moves **forward** to that package's newest release on the org feed below the train's version (the plan
   reads it, `published` in `plan.json`), or to the pin `main` already carries when `main` is ahead by train commits
   (rule (a) below), whichever is higher. It never moves back, and a range (`[x, )`), a float (`*`) or a prerelease pin
   stays as written; a package the feed does not have keeps its pin. Nothing is bumped by hand and no package ships
   only because a pin moved: the moved pins land in the train's pin commit with the in-train ones. Why: run
   38710323286 (train 0.0.2475) failed at `dotnet pack` with NU1605. `meshNet.Common` was not in that train, so
   `meshNet.Commerce.Models` kept its csproj pin `meshNet.Common 0.0.2455.8240` while its float on
   `meshNet.Commerce.Types` resolved Types 0.0.2474.11566, whose nuspec names `meshNet.Common >= 0.0.2474.11566`
   (the pin commit of train 0.0.2474.11566 that moved it never reached Commerce's `release`). Under this rule Models
   packs against `meshNet.Common 0.0.2474.11566`.
6b. **Hosts** (Phase 2, built; the meshNet #301 back-merge failure: meshNet.Api pinned meshNet.Networks
   0.0.2474.11566 while its code needed the 0.0.2480.14757 train 0.0.2480.14757 had just published, and nothing built
   the host). Every manifest `hosts` entry is cloned at `ref` (a dry run's `ref-overrides` may name it) and read like a
   package repository, but its projects never become package owners or edges: a host produces nothing for the train.
   A host is **in the train** when its ref has commits `main` lacks, or when any manifest package one of its projects
   references is in the train (a direct reference is enough: whatever depends on an in-train package is in the train
   itself). It is built **last**, after every package repository, so everything it can restore from this train is in
   the local feed. Its pins resolve exactly as a package's do (`pin_train_versions` with its own train version for an
   in-train package, else `newest(published, carry)`), the local feed is added to its `nuget.config` (left untouched
   when no package is in the train: a `packageSourceMapping` source with no pattern fails restore), then its `build`
   target is built and its `solution` (test target) tested, with the manifest's `test-env`/`test-args`, against
   packages only (no source-graph switch: what a host proves is that it builds and passes against what ships). A host
   failure fails the build step, so nothing is published. A host is never packed or pushed. On a live train its pins
   are its `[train <id>] pin …` commit on `release`, and promotion moves `main` to it after every package repository
   (rule (a), stranding and promote-only apply unchanged). The train dispatches nothing itself (`dispatch-token` stays
   unused): its `hosts-promoted` output names the hosts whose `main` moved, and the caller's wrapper fires one deploy for
   the whole train from it, after the last host moved (owner, 2026-10-18, "Cut all three": one deploy per train, not one
   per host `main` push). meshNet's entry mirrors its
   `ci.yml`: `{"repo": "meshNet", "build": "meshNet.Api.slnx", "solution": "meshNet.Tests.slnx"}` (both suites run
   in-memory, no services).
6c. **Split** (built; the 2026-11-13 release: five live dispatches in a row each met a change a lane had merged into
   `release` since the dispatch before it, a new interface member one time, a new rule another, so no train saw the
   commits the last one had tested). Lanes never stop merging into `release`, so a release needs a branch of its own.
   The `split` input names one. Before the plan, every manifest repository and host that has no branch of that name
   gets one at `release`'s tip; one that already has it is left exactly as it is. The train then assembles from the
   split branch and, live, promotes it. `release` is not read and keeps taking lane work. A fix for the release merges
   into the split branch (and into `release`), and a dispatch with the same `split` continues the same release: it sees
   the commits the last run tested plus that fix, and nothing else. A dry run splits too, so a rehearsal and the live
   run that follows it build the same commits. After the live train, `main` is ahead of `release` by the train's own
   commits, which the next train from `release` reconciles (rule (a)); a fix merged only into the split branch has to
   be merged into `release` first, and that train's plan refuses the repository until it is. Nothing deletes a split
   branch: it is the record of what the release was cut from.
7. **Promote and deploy.** Merge `release` into `main` in every selected repo (fast-forward), tag `train/<id>`. For each
   host in the manifest with `deploy: true`, fire the existing shared `dispatch-deploy` (meshNet.Hosting azd) or the
   `deploy-host.yml` here (Merryn tenant hosts). Static web apps (Web.Vocab, Web.Pay) deploy themselves on the push to
   `main` as they do today; they simply get that push on the cadence.
8. **Record.** Write the train summary (repos, packages and versions, items) to the run summary and `POST` it to
   Merryn as a release (the `list_releases` record FEAT-0114 added; today it is empty for meshNet).

#### The stage boundary: no repository code where a token is (coordinator:C155, 2026-12-02)

The "one job" above was the original design. Its flaw: the build step ran every repository's own code (MSBuild targets,
test code) in the checkouts under `_train/src/<repo>`, and the promote step later pushed from those same checkouts with
`-c http.extraHeader=AUTHORIZATION: basic <org PAT>`. Build code could write the checkout's `.git/config`
(`url.<x>.insteadOf`, which `-c` cannot override, a `pushurl`, `http.*`, `credential.*`) and redirect where the header
went; it also ran beside `PACKAGES_TOKEN`, which callers map to the same PAT. C149 closed the LFS and hook routes only.
The owner approved isolation (`q-coordinator-approve-an-isolated-release-train-build-and-priv`), read-only package
access for the build (`q-coordinator-confirm-read-only-package-access-for-the-isolate`), and the registry as the
ownership source with an exact caller declaration as the fallback (`q-coordinator-choose-the-trusted-package-ownership-source-for`);
decision docs `2026-11-28-c155-release-stage-isolation.md` and `2026-11-30-c155-offline-artifact-boundary.md` in
meshNet.Docs. The train is now three jobs:

1. **source** (trusted: `repos-token`, a fresh runner, the reusable workflow's own script). Validates the manifest
   against the caller's organization and plain repository names, which become the only approved destinations. Cuts the
   split. Fetches each repository into a bare repository of its own (its ref, `main`, the `train/*` tags), resolves the
   full shas, reads the stamp, and hands the build job one git bundle per repository plus the manifest and
   `source.json`, sealed in one tar whose SHA-256, like the record itself, is a job output no later job can change.
   Archives each riding frontend for its gate, with the archive's digest in the matrix row. Runs no file of any
   repository. For `promote-only` it resolves the commit each manifest repository is read at.
2. **train**, the build (no secret; the run's own `GITHUB_TOKEN` with `contents: read` and `packages: read`). Checks the
   handoff's digest and clones from the bundles. Plan, build, test, pack, and `promote-only`'s package discovery (which
   needs MSBuild) all run here. Its `plan.json`, local feed and `discovery.json` leave sealed, with the digest as its
   output.
3. **release** (trusted: both tokens, a fresh runner). Takes the build's archive only at that digest, extracting only
   `plan.json`, `discovery.json` and `feed/*.nupkg`, and treats them as data. `verify` refuses, before anything is
   published or pushed: another run, ref, stamp or dry-run flag than the source record's; a base sha that is not the
   one the source job resolved; a package whose id the registry links to another repository (or that neither the
   registry nor the manifest's `package-owners` places); a file whose name, nuspec id or version disagree or that does
   not carry the stamp; an in-train dependency on another version; a label that does not follow. It then fetches each
   selected repository fresh by URL and rebuilds the train's commits itself (reconcile merge and pin commit, dated at
   the stamp, so the same change on the same parent is the same commit) from the source record, the validated versions
   and the feed, and requires them to be the commits the build packed and tested and that each nuspec names (on a dry
   run, the same pins). `publish` pushes only the packages `verify` staged, from an empty folder. `promote` and
   `promote-only` push only from the release job's own repositories. A trusted job refuses every `dotnet` command but
   `dotnet nuget push`.

Every git command that carries the token (`clone`, `fetch`, `push`, `ls-remote`) names exactly one approved URL (never a
remote such as `origin`), runs with `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null` and no inherited `GIT_*`
variable, resets `credential.helper`, and first checks the repository it runs in (`check_clean_git`): a plain `.git`
directory or a bare repository this stage created, no alternates or worktree config, and nothing in its config beyond
what `git init` writes. Every other git command runs without the header. Serialization moved to a workflow-level
concurrency group, since a job-level one cannot hold across three jobs.

`StageBoundary.test_build_code_that_rewrites_git_config_cannot_redirect_the_promotion` is the item's test: a host whose
build appends an `insteadOf` and a `pushurl` to its checkout's `.git/config`, pointing at a local catch server; the
promotion reaches only the real remote and the catch server sees nothing. On the one-job workflow it fails: the push
carries the token to the catch server.

**Rollout, owner-provisioned.** The build job restores private packages with the caller's `GITHUB_TOKEN`, so (a) the
caller grants `permissions: { contents: read, packages: read }` on each job that calls this workflow, and (b) every
private package in the restore graph grants the caller repository read access ("Manage Actions access"). Without
either, the build's restore fails and nothing is published. Without (a) the run does not start at all: GitHub fails it
with "nested job 'train' is requesting 'packages: read', but is only allowed 'packages: none'". A package the registry
cannot link needs a `package-owners` entry in the manifest.

Activation order, each step on the owner's go, because callers pin `@main` and the merge itself activates the workflow:
1. the caller's change granting `packages: read` on its `train` and `frontends` call jobs reaches the branch the train
   runs from (harmless on the workflow before this change);
2. the package-access inventory is complete: every private package in the restore graph grants the caller repository
   Actions read access;
3. a dry run of the caller pinned to the new workflow sha passes;
4. only then the merge. The frontends call of the next live train then qualifies the workflow-level concurrency group.

**The record acts only on what the release job verified.** The build's `plan.json` reaches the release job, and build
code writes it (and the build job's outputs). `record` therefore acts only on a plan that verify, promote or promote-only
wrote in that job, marked by its SHA-256 under `release/`, which the build archive cannot carry: the GitHub releases
(manifest repositories this job promoted, under the manifest's organization), the `merryn-release` output and the Merryn
record. The run's dry-run flag is the dispatch input, never a plan's. Without such a plan, `record` writes a summary from
the source record and nothing else; the build job writes its own (unverified) summary on its own page. Verify runs
whatever the build's outputs say, fails when its `selected` or `version` output disagrees with its plan or its frontends
with the source stage's, and publish and promote follow verify's own selection. Item keys come from the source stage.

#### When `release` moves while the train runs (coordinator:C44, from train 0.0.2474.11566)

Lanes merge into `release` continuously, so a merge landing between plan and promote is the common case, not an edge
case. The first live train hit it: Commerce's `release` moved at 06:30Z, the pin commit's push was refused, and the
promote step stopped there, leaving Commerce, Pay and the four External.* repos published but not promoted.

- **Promotion never stops at the first repo.** Publication already happened, so each repo is promoted on its own; one
  that cannot be (main moved by someone else, a refused tag) is recorded as **stranded** with the sha it was built from,
  the others are still promoted, and the step fails at the end naming every stranded repo. The summary prints the
  exact promote-only input to finish them.
- **The pin commit vs a moved `release`: rule (a).** `main` always takes exactly what was built and tested (the pin
  commit included) and is tagged; the pin commit goes to `release` only when that is still a fast-forward, otherwise the
  summary warns and `release` keeps the lane's merge. The next plan accepts a repo whose `main` is ahead of `release` by
  **train commits only** (author `release-train`, subject `[train …]`), and its build records `main` as merged with
  `git merge -s ours` (the tree stays exactly `release`'s; the train re-derives the pins), so `release` and `main`
  fast-forward together again. Anything else ahead on `main` is still refused.
  - Rejected (b), runner-local pins with `main == release`: the owner's 2026-10-08 decision
    (q-coordinator-release-trains-accept-the-five-recommended-setti, setting 4) is that the train commits the pins as
    `[train <id>] pin …` on `release` and `main`; (b) would leave source pins one train behind the nuspecs.
  - Rejected (c), rebase the pin commit onto the moved `release` and push both: the lane's merge would reach `main`
    without having been built or tested by this train.
- **Deploy: one per train, and by hand outside it.** A host's `main` push no longer deploys (meshNet `ci.yml` and
  meshNet.Api.Auth `deploy-on-merge.yml`, owner 2026-10-18, "Cut all three"). The caller's `deploy` job fires one
  deploy from `hosts-promoted`, including for a host whose `main` moved and was then stranded on its tag push.
  - **Hotfix outside the train:** a push to a host's `main` that the train did not make deploys nothing. Run
    meshNet.Hosting "Deploy to production" (`workflow_dispatch`) by hand afterwards.
  - **The first train after this change** must be dispatched from `release`, not `main`. A dispatch runs the wrapper
    on the branch it names, and `main`'s wrapper has no `deploy` job until a train promotes meshNet. A train dispatched
    from `main` would deploy nothing; if one was, run "Deploy to production" by hand.
- **Recovery: promote-only.** Dispatch with `promote-only: <repo>=<sha>, …` and `version: <train id>` (packages already on
  the feed). It clones the manifest, checks every entry before pushing anything (the sha is on `release` or already on
  `main`; `main` is its ancestor or ahead by train commits only; the repo is not already tagged with that train),
  re-derives that train's pins on the sha, fast-forwards `main`, tags `train/<version>`, and pushes the pin commit to
  `release` only as a fast-forward. With `dry-run: true` it checks and reports, pushing nothing. It never promotes a
  lane's later merge under an old train's stamp: the sha names exactly what was built.
  - **The pins are the ones that were packed.** The train's packages are exactly the ones on the org feed at the
    version (C47: a train publishes only what changed, so a repo it tagged or stranded may have shipped some packages
    and not others). Each repo is read at its tag, at the given sha, or at the train tag before the version, never at
    today's `release`. A pin on any other package moves forward exactly as the build moved it: to its newest release
    on the feed below the version, or to what `main` already carries when `main` is ahead by train commits. A repo that has packages on the feed at the version but is neither tagged nor named (stranded and
    left out of this dispatch) still counts as in the train, with a warning to finish it too.
  - **The version must be published.** Some manifest package must be on the org feed at the version (read from the
    NuGet v3 flat container with the packages token, fail-closed; `TRAIN_FEED` may name another service index or a
    folder), so a typo or a dry run's stamp is refused before anything is tagged. A named repo none of whose packages
    shipped in that train (a docs-only change) is still promoted and tagged. The one exception is a **host-only
    train** (no package changed, so nothing was published): when every entry is a host, an empty feed at the version
    is accepted, and the hosts' pins re-derive from the releases below the version (and `main`'s carry), the map that
    train built them against. The sha checks still apply; only the version is not vouched for by the feed.
  - **Which sha.** Use the sha the stranded summary prints (also in the Merryn release record as `strandedFrom`): it is
    the one the train built. The checks above refuse a sha off `release`, but cannot tell an older or newer sha on
    `release` from the built one.
- **A `release` that refuses the push without moving** (branch protection, the token's rights) is named on its own line
  in the summary, apart from the expected "moved while the train ran", so it cannot quietly leave `release` behind on
  every train.

The `main` push that step 7 makes must not start the old per-repo publish workflows. Those workflows are retired in
the cutover (kept as `workflow_dispatch` only for the first month, then deleted), so a `main` push triggers nothing but
the hosts' deploy wrappers.

Rough cost: one train is one job of maybe 30 to 60 minutes (every suite in the org, once). Twice a week is about
400 to 500 minutes a month. Today a single Common PR plus its main publish is on the order of 60 to 70 billed minutes.

#### The manifest

Lives in the tenant's aggregator repo (`meshNet/release-train.json`). Repos only; the dependency order is computed, not
maintained.

```json
{
  "org": "meshent",
  "repos": [
    "Patterns.Messaging",
    "meshNet.Common", "meshNet.Common.Azure", "meshNet.Common.External",
    "meshNet.Users", "meshNet.Networks", "meshNet.Profiles", "meshNet.Shares", "meshNet.Contacts",
    "meshNet.System", "meshNet.System.Authentication", "meshNet.Commerce", "meshNet.Pay",
    "meshNet.External.Carriers", "meshNet.External.Bluesky", "meshNet.External.Mastodon",
    "meshNet.External.LinkedIn", "meshNet.External.Twitter"
  ],
  "hosts": [
    { "repo": "meshNet",          "deploy": "dispatch-deploy", "pins": "exact" },
    { "repo": "meshNet.Api.Auth", "deploy": "dispatch-deploy", "pins": "exact" },
    { "repo": "meshNet.Api.Pay",  "deploy": "dispatch-deploy", "pins": "exact" },
    { "repo": "meshNet.Tower",    "deploy": "deploy-host",     "pins": "exact" }
  ]
}
```

Static web clients (vo.cab, tip.vo.cab) are listed under `frontends` (coordinator:C142, 2026-11-23): their gate runs on
the release tip in a job with no secret, and the caller promotes them, once the hosts' deploy has finished, in a job after its deploy, through promote-only with the
train's version (the `frontends-ready` output). See the README's frontends paragraph.

Mira gets the same shape with `Mira` as the one package repo and its tenant hosts (merryn-mira, meshNet.Tower) as hosts.

### 4. The one PR validation job (when asked for)

`dotnet-validate.yml` here: checkout, `setup-dotnet`, restore with the section 7 cache, the repo's source-graph test, and a
`dotnet pack` of every project into a throwaway folder (proves the nuspecs, publishes nothing). One job. It replaces the
16-way PR fan-out in Common's publish workflow and the shared `dotnet-publish.yml`'s PR mode. The private-PR sibling
mechanism (meshent/.github PR #2, `pr-dependency-projects`) solved the "PR builds against last published sibling"
problem for one repo; the source graph does the same inside a repo, and the train's local feed does it across repos.

### 5. The budget gate: throttle before GitHub does

A lockout stops everything, including the hotfix that would fix it. The gate makes the system slow down first.

- **Watch.** A step reads the org's Actions usage for the current billing cycle: the enhanced-billing endpoint
  `GET /organizations/{org}/settings/billing/usage` (filter `product=actions`), falling back to the legacy
  `GET /orgs/{org}/settings/billing/actions` (`total_minutes_used`, `included_minutes`). Needs an org owner or billing
  manager token: a dedicated `MESHENT_BILLING_PAT` org secret. It computes `used / included` and the days left in the cycle.
- **State.** It writes one org-level Actions variable, `ACTIONS_BUDGET_STATE`: `ok` (< 70 %), `soft` (70 to 90 %),
  `hard` (> 90 %, the rest is reserved for a hotfix train).
- **Enforce, for free.** Every workflow's jobs carry `if: vars.ACTIONS_BUDGET_STATE != 'hard'` (and PR validation adds
  `!= 'soft'`). A skipped job is not billed and reading a variable is not a job. The train itself runs in `soft`; in
  `hard` only a `workflow_dispatch` with `override: true` runs.
- **Where the watch runs.** First version: the first step of the train plus one daily `schedule` (about 30 billed
  minutes a month). Second version: Merryn runs it (section 6), which costs no Actions minutes at all.
- **Tell someone.** When the state changes, the watch writes a Merryn note on the coordinator board with the numbers, and
  at `hard` files a question to the owner. Today the only signal is a 2-second failed run with an annotation nobody reads.

Also set the org **spending limit** to a small non-zero amount once billing is fixed (Linux minutes are $0.006 after the
January 2026 price cut, so $20 is about 3,300 minutes). The gate then stops the burn before the limit, and the limit
keeps a bug in the gate from becoming a bill. **Owner decision** (filed): the two thresholds and the limit.

### 6. What belongs in Merryn (Mira), and what is a skill

Three layers, built in this order:

1. **Shared workflows (this repo).** `dotnet-release-train.yml`, `dotnet-validate.yml`, `actions-budget-gate.yml`.
   Tenant-neutral mechanics, public, versioned by tag as the README says. meshent/.github keeps the org-specific
   wrappers it already has (`dotnet-host-ci.yml`, `dispatch-deploy.yml`); `dotnet-publish.yml` retires with the cutover.
2. **Merryn: release management (mira board).** Items already carry a `release` field and the platform already records
   releases and correlates merges (FEAT-0114). Add: (a) a PR merged into `release` sets the item's `release` to the next
   train id, so "what is in the next train" is a board query; (b) the train's record call closes the loop: packages,
   versions, hosts, items, environment; (c) the **budget steward**: Merryn polls the usage endpoint on its existing
   correlation poll, sets the org variable, shows a gauge on the board, and files the owner question at `hard`; (d) the
   **conductor**: when the owner says yes to a proposal, Merryn checks the board for open blocking questions on items
   in the train, then dispatches the train run and watches it. (d) is what lets "release" be a Merryn verb rather than a cron line.
3. **Skill (merryn-plugin).** `/merryn:train` for the coordinator lane: show the next train (repos with
   `release != main`, items, open questions), cut a hotfix train, re-run a failed one, read the last record. Thin: it
   calls the Merryn tools and the dispatch API; the rules live in the workflow and the board.

### 7. Two habits in every workflow that survives: cancel superseded runs, cache the restore

Both are cheap and both go into the Phase 0 pass, so they land before the train exists.

**Concurrency.** Every workflow that runs on a branch or a PR carries

```yaml
concurrency:
  group: ${{ github.workflow }}-${{ github.ref }}
  cancel-in-progress: true
```

A second push 30 seconds after the first cancels the first run instead of paying for both; on a PR, `github.ref` is the
PR's own merge ref, so the group is per PR. Two workflows must **not** cancel in progress: the per-repo publish
workflows while they still exist (C32 part 3: a killed half-finished publish strands a mixed feed) and the train
(same reason, one org-wide group, `cancel-in-progress: false`). Everything else can.

**Caching.** A cold NuGet restore of a meshNet host is most of its one-minute build, and the train restores twenty repos
in one job. Cache `~/.nuget/packages`:

```yaml
- uses: actions/cache@v4
  with:
    path: ~/.nuget/packages
    key: nuget-${{ runner.os }}-${{ hashFiles('**/*.csproj', '**/Directory.Build.*', '**/nuget.config') }}
    restore-keys: nuget-${{ runner.os }}-
```

Two .NET-specific points. First, `actions/setup-dotnet`'s own `cache: true` needs `packages.lock.json` files, and a
lock file **pins a `Version="*"` reference to whatever it resolved last time**: restore then ignores newer feed packages
unless `--force-evaluate` is passed. For repos that float (every meshNet consumer today) that silently defeats the
float, so use `actions/cache` on the packages folder as above and no lock files until exact pins land (Phase 2).
Second, GitHub bills a job rounded up to the minute, so a cache that turns a 50-second job into a 20-second one saves
nothing on that job; it pays on the train (one long job, every repo) and on anything that runs over a minute. The
cache is per repository (10 GB, entries dropped after 7 days unused), so a train that runs twice a week keeps it warm.

## Rollout

**Phase 0, this week, before any new mechanism (stops the burn).**
- Fix billing once (C25) and set a small spending limit.
- In every repo: scope `push:` to `[main, release]` (meshNet's `build-meshnet-api.yml` and Common's
  `test-source-graph.yml` lose their any-branch trigger); drop `pull_request` from the publish workflows, or gate it on
  the `ci:validate` label; add the concurrency group and the NuGet cache from section 7 to every workflow that stays
  (never `cancel-in-progress` on a publish workflow). Twenty one-file PRs; a lane can do them as one item with a checklist.
- Pull the usage report per repo and workflow (the `usage` endpoint, or Settings › Billing › Usage report CSV) so the
  next phase has a before number. Expected: Common's source-graph pushes and the host build are most of it.

**Phase 1, next: the train for meshNet (packages only).**
- `dotnet-release-train.yml` here, with the manifest format and the dependency sort. Dry-run mode (assemble, no
  publish) first, run against the real repos until it is green.
- Create `release` in every manifest repo from `main`; protect `main`. Lanes retarget their PRs. Charters: one line.
- Cut over: the train publishes when the owner says yes to a proposal; per-repo publish workflows become
  dispatch-only. Record the first train on the
  board as a release.

**Phase 2: hosts, pins and the gate.**
- Hosts join the manifest; the train bumps their pins and builds and tests them against the train, and promotion is
  their deploy (built: step 6b). Consumers move to exact pins (the owner's
  standing request) now that something maintains them.
- `actions-budget-gate.yml` with the variable, thresholds and the owner alert.
- Mira adopts the same train (Mira packages, merryn-mira and Tower hosts).

**Phase 3: Merryn release management and the skill** (section 6, items 2 and 3).

## Decisions for the owner (filed as one question on the meshNet board)

1. Cadence: twice a week (Tue/Fri, recommended) or daily. **Decided 2026-10-11: neither.** No schedule; each release
   is proposed and runs only on the owner's yes (see section 3).
2. PR CI: none unless labelled (as stated, recommended) or one validation job on `ready_for_review`.
3. One version stamp per train (recommended) or per-pack stamps as today.
4. Consumers move to exact pins maintained by the train (recommended, matches the standing request) or keep floats.
5. Budget thresholds 70 / 90 % and a spending limit around $20, or other numbers.

## Open facts to verify during Phase 1

- The meshent/.github repo could not be attached to this session (hidden-path rule), so `dotnet-publish.yml`,
  `dotnet-host-ci.yml` and `dispatch-deploy.yml` were read only through their callers and the board's decision docs.
  Read them before retiring or reusing them.
- Confirm the usage endpoint's `product` filter and the token permission it needs on the current docs
  (the legacy endpoint needs `admin:org` on a classic token). Confirm the Linux per-minute price on the live pricing page.
- Reusable workflows from this public repo are callable from the private tenant repos as they are today for
  `deploy-host.yml`; the private meshent/.github workflows rely on the org "accessible from repositories in the
  organization" setting. Keep both.
- Native merge queues are Enterprise Cloud only for private repos, so the train does its own serialisation
  (one run at a time, `concurrency` group, `cancel-in-progress: false`).
