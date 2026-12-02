# Release guide

The PyPI project `aeon-core` already exists (0.3.0 and 0.4.0 were published from the old code). The TestPyPI project does not exist yet. No container image has been pushed. Every step below is done by the maintainer. Tagging and pushing are manual.

## One-time setup

### 1. PyPI and TestPyPI: pending trusted publishers

No API tokens are used. Add a trusted publisher on each index before the first release.

PyPI: the project exists, so add the publisher on the project itself (<https://pypi.org/manage/project/aeon-core/settings/publishing/>), not as a pending publisher:

| Field | Value |
|---|---|
| PyPI project name | `aeon-core` |
| Owner | `richardsonlima` |
| Repository name | `aeon-core` |
| Workflow name | `release.yml` |
| Environment name | `pypi` |

TestPyPI (<https://test.pypi.org/manage/account/publishing/>): same values, environment name `testpypi`.

### 2. GitHub environments

Repository Settings > Environments:

1. Create `testpypi` and `pypi`.
2. On each, enable "Required reviewers" and add `richardsonlima`.
3. On `pypi`, restrict "Deployment branches and tags" to tag pattern `v*`.

### 3. Docs hosting (pick one)

The public site is `richardsonlima.com.br/aeon/docs`, served from the `richardsonlima.github.io` repository. `docs.yml` always builds with `mkdocs build --strict` and uploads the site as an artifact. Deployment has two options.

**Option A: Pages of this repository (wired in `docs.yml`).** Settings > Pages > Source: GitHub Actions. The job `deploy` runs on pushes to `main` and publishes to `https://richardsonlima.github.io/aeon-core/`. Link to it from the public site. Caveat: the URL differs from `/aeon/docs` and `site_url` in `mkdocs.yml` must match whichever option you use. If you do not want Pages, leave the setting off and the `deploy` job fails harmlessly (the build job still validates the docs).

**Option B: push the built site into `richardsonlima.github.io/aeon/docs` (manual, not enabled).**

1. Generate a deploy key pair: `ssh-keygen -t ed25519 -f aeon-docs-deploy -N ""`.
2. Add the public key to `richardsonlima.github.io` (Settings > Deploy keys, write access).
3. Add the private key to this repository as an environment secret `DOCS_DEPLOY_KEY` in a new environment `docs-site` with a required reviewer.
4. Add a job that checks out `richardsonlima.github.io` over SSH, replaces `aeon/docs/` with the contents of the `docs-site` artifact, commits and pushes. Not written here on purpose: enable it only after you accept a CI job having write access to the other repository.

## Versioning

While the project is on 0.x, the version says what kind of release it is:

| Release | When | What it may contain |
|---|---|---|
| `0.X.0` (minor) | It closes a planned cycle whose scope was announced in `docs/roadmap/agent-sdk.md` before work started. | New features, and the only place where behaviour or the public API may change. A change of that kind is announced as deprecated in the previous minor first. Release notes open with the highlights. |
| `0.X.Y` (patch) | Something useful has landed on `main` since the last release. | Bug and security fixes, documentation, CI, and small opt-in additions that change nothing that already exists: a new keyword argument whose default keeps today's behaviour, a new helper, a new event field. |

- When in doubt between a patch and a minor, it is a patch.
- A patch never changes a signature, a default or an audit record format.
- Fixes go to `main` first. Only the latest minor line gets patches, and `SECURITY.md` names that line.
- 1.0.0 comes when the public API is declared stable. After that, the usual Semantic Versioning rules apply.

## Cut a release

1. Make sure `main` is green and every branch meant for the release is merged.
2. On a branch `chore/release-X.Y.Z` from `main`, set the version in `src/aeon/_version.py`, `docs/reference/openapi.json` and the "Latest release" line of `README.md` and `README.pt.md` (version and a few words on what it brings). The READMEs describe the latest release only: no notes about older versions, which belong in the changelog.
3. In `CHANGELOG.md`, rename `Unreleased` to `## [X.Y.Z] - YYYY-MM-DD`, add a fresh empty `Unreleased` and update the compare links at the bottom. The release job fails if the section for the tag is missing (`python scripts/release_notes.py vX.Y.Z` shows what will be attached).
4. Open a pull request titled `chore(release): prepare X.Y.Z` and merge it when CI is green. Commits never go straight to `main` (the pre-commit hook refuses them).
5. Tag the merge commit and push the tag, yourself:

   ```bash
   git switch main && git pull --ff-only
   git tag -a vX.Y.Z -m "aeon-core X.Y.Z: <what the release brings, in a few words>"
   git push origin vX.Y.Z
   ```

6. The `Release` workflow runs: build, twine check, SBOM, provenance attestation. It then waits for your approval on `testpypi`, then on `pypi`, then creates the GitHub release with wheel, sdist and SBOM.

A dry run without a tag: Actions > Release > Run workflow, `target: testpypi`.

The build job refuses a tag that does not match `src/aeon/_version.py`, and a version that is already on PyPI. If a job after `publish to PyPI` fails, use "Re-run failed jobs": a full re-run stops at that check because the version is now on PyPI.

Tags are annotated, made with the maintainer's own name and e-mail, named `vX.Y.Z` with no suffix, and their message reads `aeon-core X.Y.Z: <summary>`. The GitHub release is titled with the bare tag (`vX.Y.Z`) and its body is the CHANGELOG section for that version.

## Verify a release

```bash
python -m venv /tmp/aeon-verify && . /tmp/aeon-verify/bin/activate
pip install --index-url https://test.pypi.org/simple/ \
    --extra-index-url https://pypi.org/simple/ aeon-core==0.5.0
aeon version
aeon doctor
```

Provenance of a downloaded wheel:

```bash
pip download aeon-core==0.5.0 --no-deps -d /tmp/aeon-dl
gh attestation verify /tmp/aeon-dl/aeon_core-0.5.0-py3-none-any.whl --repo richardsonlima/aeon-core
```

The SBOM (`aeon-core.cdx.json`, CycloneDX) is attached to the GitHub release.

## Rollback

PyPI does not allow replacing or reusing a version. To pull a bad release:

1. On pypi.org, project `aeon-core` > Manage > the release > "Yank". Installs that pin the exact version still work; resolvers skip it.
2. Fix forward: bump to the next patch version and release again.
3. Edit the GitHub release to say it is yanked and why, and add the entry to `CHANGELOG.md` and `docs/known-limits.md` if users are affected.

Do not delete the tag after PyPI accepted the upload.

## Container image

`Dockerfile` and `compose.yaml` build locally. No image is pushed anywhere by CI. The image sets `AEON_RUNTIME_ALLOW_REMOTE=1` because the process must bind `0.0.0.0` inside the container; `compose.yaml` publishes the port on `127.0.0.1` only and expects the token in `aeon.env`.
