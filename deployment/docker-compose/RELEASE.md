# Releasing PipesHub

Cutting a release should be pushing a tag and reading a status check. This
describes how that works, what each gate proves, and what to do when one fails.

## Before this existed

Images were built and pushed by hand. Nothing ran against the published
artifact, so whether a release worked was established by someone installing it
and looking. That is why releases were monthly while merges were daily: the
bottleneck was never the code, it was the verification.

## Cutting a release

First record the migration heads the release ships, and set the release the
Helm chart installs (`appVersion` in `deployment/helm/pipeshub-ai/Chart.yaml`),
on the commit you tag (`main`, or the release branch for a hotfix), in a pull
request merged before you tag (`backend/db/README.md`, Released heads). The **Release — prepare**
workflow does it: run it from the Actions tab on that branch with the version
(`0.7.1`). It opens the pull request, or says both files are already current and
you can tag. Tag soon after the merge: until the release is published, the chart
on that branch names an image that does not exist yet. A pull request it opens starts no checks on its own; close and
reopen it to run them. By hand, it is:

```bash
cd backend && python -m db.released_heads v0.7.1   # rewrites backend/db/released_heads.json
# and set appVersion: "0.7.1" in deployment/helm/pipeshub-ai/Chart.yaml
```

A pre-release leaves `appVersion` on the last stable release. A pre-release or a
hotfix needs no change to `released_heads.json` only when its migration heads are the
ones the file already records (`python -m db.released_heads --check` exits 0); one
that adds a migration runs the writer above first. Then tag the commit that holds it:

```bash
git tag v0.7.1
git push origin v0.7.1
```

The `Release — build, publish, verify` workflow
then does five things in order, stops at the first failure, and promotes
nothing unless every one passed.

| Stage | What happens | What it proves |
|-------|--------------|----------------|
| Resolve | The tag is parsed as semver, and the epochs in `backend/db/released_heads.json` must equal the tree's migration heads (on a tag push, a manual run with **promote**, or a manual run of a pre-release version). For a stable release that publishes, the Helm chart's `appVersion` must be the version | A typo cannot publish `pipeshubai/pipeshub-ai:oops`; a release cannot ship without recording its migration heads, or with a Helm chart that installs an older release |
| Build | Both variants built for amd64 and arm64, pushed under a **candidate** tag, with the licence public keys from the repository variable `PIPESHUB_LICENSE_PUBLIC_KEYS` (PEM blocks, several while a key is rotated) written in by `backend/nodejs/apps/docker/pin-license-keys.js` | The image builds reproducibly from the tag, and trusts only PipesHub's licence keys. Without the variable, a build fails once the licence is enforced (`LICENSE_ENFORCED` in `license-policy.ts`); until then it builds as before, reading the key from its environment, and warns in the build log |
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
| `engines` | A failed engine lane or tools-layer licence scan, or one skipped for want of its built image |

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

## What the gates actually check

Verification runs on both architectures the build publishes. Docker resolves a
multi-arch tag to whatever the runner is, so testing only on x64 would promote an
arm64 image that had never been started; each job asserts its own architecture
first, so a runner change cannot silently turn this back into four x64 runs.

**First-run smoke** (`tests/published_hub_smoke.sh`) installs from the published
image with `install.sh --yes`, waits for the app to report healthy, confirms the
running container is the expected image and has not crash-looped, and checks the
host can reach the health endpoint.

**Upgrade smoke** (`tests/upgrade_smoke.sh`) installs the previous release,
creates an organisation, an admin and two knowledge bases through the API,
upgrades in place, then checks the stack returns healthy, the admin can still
sign in, and the knowledge bases are still there. It also asserts that
`SECRET_KEY`, `MONGO_PASSWORD`, `REDIS_PASSWORD` and `QDRANT_API_KEY` are
unchanged — an upgrade that regenerates them leaves every encrypted value in the
database unreadable, which looks like data loss and passes a health check.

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

Name the version to upgrade from explicitly in that case:

```bash
PIPESHUB_BASE_VERSION=0.6.0 bash deployment/docker-compose/tests/upgrade_smoke.sh
```

or set `PIPESHUB_BASE_VERSION` on the workflow run. It is not needed once one
semver tag has been published, which is why it is not set by default.

## When a gate fails

The release is not published. `:latest` still points at the previous image, so
Compose installs and running clusters are unaffected. The Helm chart on the
branch already names the new version: a chart install or upgrade from it without
an explicit `image.tag` cannot pull its image until the release is published.
Until then, use the chart of the last release's tag, or set both `image.tag` and
`config.sandboxDockerImage` to the last release's images. Diagnostics — container logs and the health payload — are
attached to the run as artifacts.

Fix forward and tag again: delete the failed tag on both sides first
(`git push --delete origin v0.7.1 && git tag -d v0.7.1`) and tag the corrected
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
| Resolve: `appVersion ... is not` the version | As above: run the prepare workflow for the version and merge its pull request. After a tag push, delete the failed tag and tag the merge commit. A manual run with **promote** made no tag to delete: tag the merge commit, or run it again with **Use workflow from** set to `v<version>`, since only a run from a tag signs the images |
| A runner that shut down, a registry or network timeout, before **Publish release tags** | **Re-run failed jobs** on the run. Nothing was published, so a re-run is safe |
| **Publish release tags**, partway | A tag push publishes with promote, which overwrites: **Re-run failed jobs**, unless a newer release has published since (a re-run would move `:latest` and `:slim` back to this one): then fix forward with the next patch version. A manual run of a prerelease without promote stops at the partial set it left: delete those tags on Docker Hub and re-run it, or run it again with **promote** from the release tag (**Use workflow from**: `v<version>`), not a branch, since only a run from a tag signs the images |
| Verify, Security, Scan | A real problem in the release: fix forward and tag again, as above |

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
./rollback.sh 0.6.0       # back to a specific version
./rollback.sh --dry-run   # show what would happen
```

Rollback verifies the target image exists before touching anything and keeps a copy
of `.env`. If the older version does not become healthy, it says that the rollback
failed, restores `.env` and starts the version that ran before again.

**A rollback undoes code, not data.** If the release you are undoing migrated
data, the older image may not understand it and the correct recovery is
restoring a backup. The script says so before proceeding.

**A rollback keeps these Compose files.** A target image older than the release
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
| `DOCKERHUB_TOKEN` | Secrets | Pushing images |
| `PIPESHUB_PROBE_URL` | Variables | The deployment to probe; the probe skips if unset |
| `PIPESHUB_PROBE_TOKEN` | Secrets | Only if health needs auth |

The base images (`pipeshubai/pipeshub-ai-base:python-deps`, `:python-deps-slim`,
`:runtime`) are still built deliberately rather than on every release — see the
header of `Dockerfile.base`. The release workflow pulls them and fails clearly if
they are missing, rather than silently rebuilding a forty-minute layer.

## Testing the tooling itself

These scripts take destructive actions against real deployments, so the logic
that decides *whether* to act is tested on its own — no Docker, no network:

```bash
bash deployment/docker-compose/tests/release_tooling_test.sh
bash deployment/docker-compose/tests/installer_test.sh
```

Both run on any pull request touching `deployment/docker-compose/`.
