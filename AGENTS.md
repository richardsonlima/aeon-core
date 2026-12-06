# AGENTS.md

Instructions for coding assistants and new contributors working on aeon-core. Humans should also read [CONTRIBUTING.md](CONTRIBUTING.md).

## Layout

- `src/aeon/`: the package (gate in `axioms/`, audit, baseline, chaos, adapters, agents SDK, runtime, MCP servers, CLI).
- `tests/`: pytest suite. Unit tests never touch the network.
- `docs/`: mkdocs site, English (`*.md`) and Portuguese (`*.pt.md`). `docs/claims.yaml` maps every claim to its evidence.
- `campaigns/`, `benchmarks/`: chaos campaigns and benchmarks that back published numbers.
- `controlplane/`: static UI served by the runtime.

## Tooling

Use `uv` for every environment and dependency operation. Do not call `pip`, `poetry` or `conda` directly, and do not create ad hoc virtual environments.

```bash
uv sync --group dev --extra runtime
uv run --no-sync pytest
uv run --no-sync ruff check . && uv run --no-sync ruff format --check .
uv run --no-sync mypy --strict
```

Docs need Python 3.12: see "Docs" in CONTRIBUTING.md.

`.mcp.json` serves these docs over MCP (`aeon docs mcp`, read-only, stdio) to coding assistants that support it. Run `uv sync` once before the first use.

## Rules

- **Core stays dependency-free.** Optional features go behind an extra and are imported lazily. A new dependency needs a written justification in the pull request.
- **Public API is stable.** Do not change public signatures without a `CHANGELOG.md` entry that calls out the break. New parameters are keyword-only with a default (`*, new_param: str = "default"`).
- **Every action goes through the gate.** Never add a code path that runs a tool without the gate deciding first.
- **Types and docstrings.** Full type hints, `mypy --strict` clean, Google-style docstrings. Types live in signatures, not in docstrings.
- **Tests.** Every feature and bug fix comes with tests. Coverage must not drop below `fail_under` in `pyproject.toml`. Tests are deterministic and fail when the logic is broken.
- **Security.** No `eval`, `exec` or `pickle` on untrusted input. No bare `except:`. No secrets in code, tests, logs or fixtures.
- **Claims need evidence.** Any claim in docs, README or release notes has an entry in `docs/claims.yaml`. Unfavourable results are published in `docs/known-limits.md`, never dropped.
- **Docs in both languages.** Change `foo.md` and `foo.pt.md` together. Project text is written in English, except the `.pt.md` translations.
- **Changelog.** Add user-visible changes under `## [Unreleased]` in `CHANGELOG.md` (Keep a Changelog format).

## Branches, commits and pull requests

- Branch names: `<type>/<short-kebab-description>`, where type is `feature`, `fix`, `docs`, `chore`, `ci` or `release` (e.g. `feature/token-streaming`).
- Commits and pull request titles follow Conventional Commits: `type(scope): description`, lowercase after the colon, imperative mood. Types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`. Scopes: `axioms` (the gate), `audit`, `baseline`, `chaos`, `adapters`, `agents`, `runtime`, `mcp`, `cli`, `controlplane`, `config`, `examples`, `benchmarks`, `campaigns`, `docker`, `docs`, `deps`, `deps-dev`, `release` (as in `chore(release): prepare 0.7.0`). The `PR title` workflow checks pull request titles against this list. Breaking changes use `!` (`feat(agents)!: ...`).
- Pull request description: start with `Closes #N` when there is an issue, explain why, and add a `## Release note` section for user-visible changes.
- No co-author trailers or tool-generated footers in commits or pull requests.

## GitHub Actions

- Workflows are moving to actions pinned by full commit SHA, with the version in a comment (`uses: owner/action@<sha> # v1.2.3`). Every new or changed step, including `actions/*`, uses a pinned action.
- Workflows default to `permissions: contents: read`; elevate per job only.
- Workflows pass the zizmor audit (`uvx zizmor .github/workflows`, config in `.github/zizmor.yml`). Every `actions/checkout` sets `persist-credentials: false`.

## Releases

Follow [RELEASE.md](RELEASE.md). The source of truth for the version is `src/aeon/_version.py`; tags are `vX.Y.Z` and must match it.
