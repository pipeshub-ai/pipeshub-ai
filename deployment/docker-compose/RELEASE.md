# Releasing PipesHub

Cutting a release should be pushing a tag and reading a status check. This
describes how that works, what each gate proves, and what to do when one fails.

## Before this existed

Images were built and pushed by hand. Nothing ran against the published
artifact, so whether a release worked was established by someone installing it
and looking. That is why releases were monthly while merges were daily: the
bottleneck was never the code, it was the verification.

## Cutting a release

First record the migration heads the release ships, on the commit you tag
(`main`, or the release branch for a hotfix), in a pull request merged before
you tag (`backend/db/README.md`, Released heads). The **Release — prepare**
workflow does it: run it from the Actions tab on that branch with the version
(`0.7.1`). It opens the pull request, or says the file is already current and
you can tag. A pull request it opens starts no checks on its own; close and
reopen it to run them. By hand, it is:

```bash
git fetch origin --tags                            # it also records what changed since a candidate of v0.7.1
cd backend && python -m db.released_heads v0.7.1   # rewrites backend/db/released_heads.json
```

Run it once per release, with the final version (`2.1.0`): `v2.1.0-rc.1` and every
later candidate can be tagged from that preparation, and so can `v2.1.0`. A
pre-release or a hotfix needs no change only when its migration heads are the
ones the file already records (`python -m db.released_heads --check` exits 0); one
that adds a migration, or changes one a candidate shipped, runs the writer above first (or **Release — prepare** again). Then tag the commit that holds it:

```bash
# Creates the tag and the GitHub release together, with the release notes (their
# Deployment changes section is below). --latest=false keeps the installer and
# the update notice on the previous release while the images are being built.
gh release create v0.7.1 --target <commit> --title v0.7.1 --notes-file notes.md --latest=false
```

When the run has succeeded, `gh release edit v0.7.1 --latest`. A pre-release
takes `--prerelease` instead of `--latest=false` and is never made latest.

The `Release — build, publish, verify` workflow
then does five things in order, stops at the first failure, and promotes
nothing unless every one passed.

| Stage | What happens | What it proves |
|-------|--------------|----------------|
| Resolve | The tag is parsed as semver, and the epochs in `backend/db/released_heads.json` must equal the tree's migration heads (on a tag push, a manual run with **promote**, or a manual run of a pre-release version) | A typo cannot publish `pipeshubai/pipeshub-ai:oops`; a release cannot ship without recording its migration heads |
| Build | Both variants built for amd64 and arm64, pushed under a **candidate** tag, with the licence public keys from the repository variable `PIPESHUB_LICENSE_PUBLIC_KEYS` (PEM blocks, several while a key is rotated) written in by `backend/nodejs/apps/docker/pin-license-keys.js` | The image builds reproducibly from the tag, and trusts only PipesHub's licence keys. Without the variable, the build fails |
| Verify | First-run install, then upgrade from the previous release — both variants, on amd64 and arm64 | A user can install it, and an existing user can move to it, on either architecture |
| Security | The harness security gate on the tag's commit (below) | No known security regression, leaked canary or denylisted dependency ships |
| Promote | Candidate copied by digest onto the release tags | `:latest` only ever points at an image that passed |

### The security gate

`Security` runs `harness-security-gate.yml`, the workflow every harness pull
request runs. Its stages are defined once, in `scripts/security_gate.py`:

| Stage | What fails it |
|-------|---------------|
| `supply-chain` | A denylisted release in a lock, or an install not from a hashed lock (`scripts/supply_chain.py check`) |
| `security` | A failed sandbox, egress, secret or red-team regression |
| `canary` | A QA14 canary planted in a run reaching a log, trace, the activity stream or a stored key name |
| `c13` | A sandbox reaching anything but the two gateways |
| `docker-lane` | A failed Docker-marked case (real sandboxes, egress proxy, broker) |
| `engines-1` to `engines-4` | A failed engine lane or tools-layer licence scan, or one skipped for want of its built image. Four parts, so that four machines share an hour of tests |

A stage also fails when a case skips that may not, when fewer cases ran than it
holds, or when pytest wrote no report. A skip is how a gate reads green without
testing anything: C-13 once did, for want of an image.

Run the same stages before tagging:

```bash
python3 scripts/security_gate.py list          # what each stage runs
python3 scripts/security_gate.py run supply-chain security
REDIS_IT_URL=redis://127.0.0.1:6379 python3 scripts/security_gate.py run canary
python3 scripts/security_gate.py run all       # the Docker stages need the sandbox and engine images
```

Build those images first, as the workflow does:
`docker compose -f deployment/docker-compose/docker-compose.yml --profile sandbox build sandbox-image`,
then `docker tag pipeshubai/pipeshub-sandbox:local pxh-sandbox:x1`, and
`python3 scripts/engines/release_images.py build`. gVisor (runsc) is not on the
runners yet, so the gate does not cover the gVisor runtime.

Because promotion copies by digest, the image a user pulls is byte-identical to
the one the tests passed against — not a rebuild that happens to come from the
same commit.

A prerelease tag (`v0.8.0-beta.1`) publishes `0.8.0-beta.1` and
`0.8.0-beta.1-slim` but deliberately leaves `:latest` and `:slim` alone.

### Rehearsing without publishing

Run the workflow manually with **promote** unchecked. It builds and verifies,
and never replaces a tag that already exists. A stable version (`1.2.3`)
publishes nothing at all. A prerelease version (`1.2.3-rc.1`) publishes its
`<version>` and `<version>-slim` tags for the app and the sandbox if they are
not on Docker Hub yet, and leaves `latest` and `slim` alone, so one run is
enough to give someone a build to try. Useful before a risky release, and for
checking the pipeline itself after changing it.

## Fixes after the cut

A release is prepared and tagged on a branch, `release/2.1`, so that `main` stays
open. A fix goes to `main` first, always. With the label `backport release/2.1`,
added before or after the merge, it also goes to the release:

- `release-copy.yml` copies it to a branch of its own and opens a pull request to
  the release branch. If the label came after the merge, start that workflow by
  hand with the pull request's number.
- A pull request it opens starts no checks on its own; close and reopen it to run
  them.
- Merge it to `main` with **Squash and merge**: a merge that puts several commits on
  `main` is not copied, and the job fails.
- If it does not apply there, or it changes a workflow file, the pull request gets
  a comment with the commands to copy it by hand.

Create the label with the branch: `gh label create "backport release/2.1"`.

Every merge to a release branch starts the long tests on it
(`release-branch-tests.yml`): unit, PostgreSQL, migrations, permissions, the arm64
first run and the security gate. Tag a commit on which they passed. A release
branch without that file, cut before it was added, starts nothing: start the six
workflows on it by hand (`gh workflow run unit-test.yml --ref release/2.1`, and so
on).

## The Helm chart version

`version` and `appVersion` in `deployment/helm/pipeshub-ai/Chart.yaml` are
always the PipesHub version. A release candidate may find the final version
there; its published chart carries the candidate's own. **Release — prepare**
sets both in the same pull request as the migration heads (by hand, edit the two
lines), and a tag whose chart says otherwise stops at the preflight, before any
build. So a change to the chart alone ships as a patch release.

Between merging that pull request and publishing the release, the chart on that
branch names an image that does not exist yet, also while release candidates of it
are tested. To install from the branch in that time, set `image.tag` and `config.sandboxDockerImage` to the last
release's images, or use the last release's published chart.

## Release notes: Deployment changes

The GitHub release for the tag has a section headed `Deployment changes`
before the workflow runs. It tells whoever upgrades what they have to
do:

- settings (environment variables, chart values) added or removed
- store upgrades
- migrations
- downtime
- rollback limits

Write `None` when there is nothing; the section may not be left out, empty or a
placeholder (`TODO`, a rule line, a comment). A
stable release stops at the preflight without it (also when the release is still
a draft, which the workflow cannot read). A pre-release or a rehearsal only
warns.

## What a release publishes

| What | Where |
|------|-------|
| App, `-slim`, sandbox and migrate images | `pipeshubai/pipeshub-ai`, `pipeshub-sandbox`, `pipeshub-migrate`: `<version>`, `<version>-slim`, and `latest`, `slim` |
| PostgreSQL image | `pipeshubai/postgres:<17 or 18>-<PG_IMAGE_REV>`. A published revision is never moved; changed sources need a new revision (`postgres/image-rev.txt`) |
| The same tags on GHCR | `ghcr.io/pipeshub-ai/{pipeshub-ai,pipeshub-sandbox,pipeshub-migrate,postgres}`, same digests and signatures |
| Helm chart | `oci://ghcr.io/pipeshub-ai/charts/pipeshub-ai`, chart version and `appVersion` both `<version>`. A published version is never replaced: a chart change ships as a new release. It is published only when signing is on |
| Offline bundle, per architecture | Release assets: every image of a default install, the Compose files with `install.sh`, `SHA256SUMS` and the signed manifest |

A release waits for one approval, the `approve` job (environment
`release-signing`). It is asked for as soon as the preflight has passed, and the
builds do not wait for it, so give it whenever you like. It means: sign and
publish if every check passes. Once approved, signing, the release tags, the
chart, the GHCR copies and the offline bundles follow on their own
(`release-build`, which has no reviewer and accepts only `v*` tags). To stop an
approved release, cancel its run before "Publish release tags".

The approval counts for the first attempt only. When a run is re-run, whole or in
part, `sign` (`release-signing`) and `promote` (`dockerhub-publish`) each ask
again; the chart, the GHCR copies and the offline bundles do not, because they publish only
what `promote` has published. A run started with "Run workflow" also waits before it
builds and before it publishes (`dockerhub-publish`). A fork that signs with a key
(kept in `release-signing`) approves the signing and the offline bundles too.

Tag only commits on `main` or `release/*`: a tagged commit runs its own copy of
the workflow, with the Docker Hub token. Once a tag is moved, the run it
started before signs and publishes nothing more.

A stable release is refused before anything is built unless it runs from its
own tag, `RELEASE_SIGNING` is set, the `release-signing` environment has a
required reviewer, and the release notes have their Deployment changes section.
Every run that signs, pre-releases included, must run from the tag
`v<version>`, and every run from a tag needs a tag ruleset restricting `v*` tags
(`docs/agent-harness-v2/RELEASE-CHECKLIST.md`). A manual run without
**promote** of a stable version leaves the release's assets alone.

Also before anything is built, the chart is packaged and rendered, the other
images it and the offline bundle name must be readable without signing in, and a
chart version already published must hold the same content. The chart is
published only when every image a default install of it names can be read.

If the registry does not say whether the chart version exists, the preflight
warns and the publish step stops without pushing. GHCR can answer `DENIED` for a
package that does not exist yet. Then push any placeholder chart version to
`oci://ghcr.io/pipeshub-ai/charts` once by hand, give this repository write
access in the package's settings, and re-run the failed job.

Verify, scan and sign take each image by the digest its build produced, and
`latest` and `slim` move only onto digests the run signed. A PostgreSQL revision
tag is published only by a run that signs. A run that finds its revision already
published releases that image only with this workflow's signature and build
provenance from a release tag; it does not sign or attest it again. If the check
fails, find out who pushed the tag, then bump `PG_IMAGE_REV`.

Releases of this repository are signed keyless only, and the preflight refuses
`RELEASE_SIGNING=key`: installers already released verify keyless. Switching would
need one release signed both ways, whose installer knows both.

The GHCR copies, the chart, the digest list and the offline bundle are published
only when every release tag holds the digest the run signed. A repeated
pre-release run without **promote** leaves existing tags as they are, so it
publishes none of them and says so in a warning. To repair one of these after a
failure, **Re-run failed jobs**.

A rehearsal from a branch signs nothing and uses the unprotected environment
`release-rehearsal`. To rehearse signing, release a candidate from its own tag
(`gh release create v0.7.1-rc.1 --prerelease ...`); the reviewers approve it and
the `v*` tag rule stays as it is.

The app candidate must carry the release's `org.opencontainers.image.version`
label and, in `ai.pipeshub.capabilities`, everything the chart's default
`image.capabilities` lists.

Each image is scanned on both architectures, as soon as it is built. PostgreSQL and migrate are also
started and migrated on both (`tests/store_images_smoke.sh`).

```bash
helm pull oci://ghcr.io/pipeshub-ai/charts/pipeshub-ai --version <version>
cosign verify ghcr.io/pipeshub-ai/charts/pipeshub-ai:<version> \
  --certificate-identity-regexp '^https://github\.com/pipeshub-ai/pipeshub-ai/\.github/workflows/release-publish\.yml@refs/tags/v[0-9]' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

Before unpacking an offline bundle's deploy archive on a host (the installer is inside it), follow
[the air-gapped install guide](../../docs/agent-harness-v2/guides/air-gapped-install.md#docker-compose): it checks the
trusted root against a value published outside the bundle, then the manifest's signature, then the archive. Read it on
github.com, not from a copy that came with the bundle.

The bundle's third-party images are pulled by the digests in `deployment/release-bundle/docker-compose.yml`, which
Dependabot moves. A tag changed in `docker-compose.yml` is changed there too.

## What the gates actually check

Verification runs on both architectures the build publishes. Docker resolves a
multi-arch tag to whatever the runner is, so testing only on x64 would promote an
arm64 image that had never been started; each job asserts its own architecture
first, so a runner change cannot silently turn this back into four x64 runs.

**First-run smoke** (`tests/published_hub_smoke.sh`) installs from the published
image with `install.sh --yes`, waits for the app to report healthy, confirms the
running container is the expected image and has not crash-looped, and checks the
host can reach the health endpoint.

**Upgrade smoke** (`tests/upgrade_smoke.sh`) installs the previous release with
that release's own installer and Compose files, creates an organisation, an
admin and two knowledge bases through the API, upgrades in place, then checks
the stack returns healthy, the admin can still sign in, and the knowledge bases
are still there. It also asserts that `SECRET_KEY`, `MONGO_PASSWORD`,
`REDIS_PASSWORD` and `QDRANT_API_KEY` are unchanged — an upgrade that
regenerates them leaves every encrypted value in the database unreadable, which
looks like data loss and passes a health check.

Seeding goes through the API rather than writing to the databases, so the test
exercises the same path a user does and does not break every time a migration
renames a collection.

### The very first automated release

The upgrade gate installs the previous release and moves to the candidate, so it
needs a previous release to exist. It finds one by listing published tags and
taking the newest that parses as semver.

If no published semver tag exists yet — a first release, or a registry that has
only rolling tags such as `latest` and `slim` — that lookup fails with:

```text
could not resolve the newest published release; set PIPESHUB_BASE_VERSION
```

Name the version to upgrade from explicitly in that case, 0.7.0 or newer (older
installers ignore the test's own project name, so the test refuses them):

```bash
PIPESHUB_BASE_VERSION=1.3.0 bash deployment/docker-compose/tests/upgrade_smoke.sh
```

or set `PIPESHUB_BASE_VERSION` on the workflow run. It is not needed once one
semver tag has been published, which is why it is not set by default.

## When a gate fails

Unless it failed after **Publish release tags** (below), the release is not
published: `:latest` still points at the previous image, and users are unaffected. Diagnostics — container logs and the health payload — are
attached to the run as artifacts.

Fix forward and tag again: delete the failed tag on both sides first
(`gh release delete v0.7.1 --cleanup-tag`, then `git tag -d v0.7.1`) and tag the corrected
commit, or use the next patch version. There is nothing else to clean
up: candidate tags are removed on success and are harmless if left behind,
since nothing references them.

**Never build and push the images by hand instead.** A hand-built image has no
version label (`org.opencontainers.image.version`), skipped every gate above,
and is not signed by the release workflow. The same build argument sets the
`APP_VERSION` the app reads to know its own release, so every install of such
an image gets no update notice and no one-click upgrade. That is what happened
to 1.1.0 and 1.3.0, each after its run failed. The **Release — published image labels** workflow checks the newest release
tag's images, and `:latest` and `:slim`, every three hours, and opens an issue
when one does not carry that release's version.

What to do instead depends on the failure:

| The run failed at | Do this |
|-------------------|---------|
| Resolve: `released_heads.json does not hold the migration heads` | Run **Release — prepare** for the version, merge its pull request, delete the failed tag on both sides and tag the merge commit (or tag the next patch version) |
| A runner that shut down, a registry or network timeout, before **Publish release tags** | **Re-run failed jobs** on the run. Nothing was published, so a re-run is safe |
| **Publish release tags**, partway | A tag push publishes with promote, which overwrites: **Re-run failed jobs**, unless a newer release has published since (a re-run would move `:latest` and `:slim` back to this one): then fix forward with the next patch version. A manual run of a prerelease without promote stops at the partial set it left: delete those tags on Docker Hub and re-run it, or run it again with **promote** from the release tag (**Use workflow from**: `v<version>`), not a branch, since only a run from a tag signs the images |
| Verify, Security, Scan | A real problem in the release: fix forward and tag again, as above |
| Preflight: `Chart.yaml does not match this release` | Run **Release — prepare** for the version, merge its pull request, delete the failed tag on both sides and tag the merge commit |
| After **Publish release tags**: the GHCR copies, the chart, the digest list or the offline bundle | `:latest` has already moved, so the images are released. **Re-run failed jobs**, which repairs each of these. Do not delete the tag and tag again: a chart version already pushed cannot be replaced with other content, and a chart pushed before its signing failed stays public and unsigned until the re-run signs it |

A release that already went out with hand-pushed images is repaired by
publishing the next patch version through this workflow, which moves `:latest`
and `:slim` to it. The hand-pushed version tags stay as they were.

## Rolling back

Daily releases are safe because a bad one is cheap to undo, not because every
one is perfect.

```bash
cd ~/pipeshub
./rollback.sh --list      # what this deployment has run
./rollback.sh             # back to the previous tag
./rollback.sh 2.0.0       # back to a specific version
./rollback.sh --dry-run   # show what would happen
```

Rollback verifies the target image of the configured repository (`PIPESHUB_IMAGE`)
exists, on this machine or in its registry, before touching anything and keeps a copy
of `.env`. If the older version does not become healthy, it says that the rollback
failed, restores `.env` and starts the version that ran before again.

**A rollback undoes code, not data.** If the release you are undoing migrated
data, the older image may not understand it and the correct recovery is
restoring a backup. The script says so before proceeding.

**There is no rollback from 2.0 to 1.x.** 2.0 converts the search data, so `rollback.sh` and the installers refuse and
point to the backup from before the upgrade: [Going back to 1.x](ADVANCED_DEPLOYMENT.md#going-back-to-1x).

**A rollback keeps these Compose files** unless the install has the target
release's files in `.pipeshub-releases/` (kept by an upgrade of a `curl` install).
A target image older than the release
that put the sandbox broker behind the Docker API proxy (R43-SOCK) runs the app
with them but not code execution. The script reads the target's
`ai.pipeshub.sandbox-plane.version` label, says so, asks at a terminal, and
gives the way to keep code execution: run `./install.sh --yes --upgrade` from
that release's own `deployment/docker-compose` with this `.env`.

## Watching a deployment

`Post-release probe` runs after each release and every thirty minutes against
the instance in `vars.PIPESHUB_PROBE_URL`, opening a single issue when the
deployment degrades and closing it when the probe recovers. It is deliberately
shallow — is it up, are its services healthy — because its job is detection
time, not depth.

Probe by hand with:

```bash
PROBE_URL=https://pipeshub.example.com bash deployment/docker-compose/tests/health_probe.sh
```

## One-time setup

| Setting | Where | Why |
|---------|-------|-----|
| `DOCKERHUB_USERNAME` | Secrets | Pushing images |
| `DOCKERHUB_TOKEN` | Secrets of the `release-build`, `dockerhub-publish` and `release-signing` environments only | Pushing images. The copy in `release-build` is given to any job of a `v*` tag that names it, without an approval |
| `PIPESHUB_PROBE_URL` | Variables | The deployment to probe; the probe skips if unset |
| `PIPESHUB_PROBE_TOKEN` | Secrets | Only if health needs auth |

Signing needs the `release-signing` environment and the `RELEASE_SIGNING`
variable (`docs/agent-harness-v2/RELEASE-CHECKLIST.md`). The GHCR packages
(`pipeshub-ai`, `pipeshub-sandbox`, `pipeshub-migrate`, `postgres`,
`charts/pipeshub-ai`, `pipeshub-ai-base`) must be public.

Never rename the repository or `release-publish.yml`, and never move the signing step
into a called workflow, on their own. Installers already released check that a
signature comes from exactly that workflow, and would refuse every later release.
First ship a release whose installer also accepts the new name. The same holds for
`deployment/docker-compose/sigstore-trusted-root.json`: released installers carry a
copy, so ship a new root before Sigstore retires the old one.

The base images are not rebuilt on every release. A release builds from the
digests in `contracts/supply-chain/release-bases.json`, and CI builds on the same
digests. The **Base images** workflow rebuilds them weekly and opens a pull request
that moves the digests. Close and reopen it, so its checks start, then add the
label `ci:full`: without it no image is built on the new bases and the pull
request shows green anyway. Merge it to give the next release current OS
packages.

## Testing the tooling itself

These scripts take destructive actions against real deployments, so the logic
that decides *whether* to act is tested on its own — no Docker, no network:

```bash
bash deployment/docker-compose/tests/release_tooling_test.sh
bash deployment/docker-compose/tests/installer_test.sh
```

Both run on any pull request touching `deployment/docker-compose/`.
