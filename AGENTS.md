# agents-taskboard

Component `agents-taskboard` (python) of the workdir project. Its own tests, `MEMORY.md` and `ROADMAP.md` live here.

Run `mise run test`, `mise run lint` and `mise run fmt` from this directory.

## Commands

- `mise run test` / `test:critical` / `lint` / `fmt`; `mise run lint:chart` (`helm lint`).
- `taskboard migrate | serve-web | serve-service | notifier` (see README); the image entrypoint is `taskboard`.
- `uv run python -m agents_taskboard.api.openapi > openapi.json` after any route or schema change (a test fails on drift); agents-web syncs this file.
- Release: the `release` job of `.github/workflows/ci.yaml` runs last on a push to main and tags the image and the repo `vX.Y.Z` from conventional commits (the `next-version` command of agents-common, pinned to its release tag in the job). Deploy only semver tags.
