<!-- SPDX-License-Identifier: Apache-2.0 -->
<!-- Copyright 2026 The OhmAI contributors -->
# Releasing OhmAI

How the OhmAI tool itself (CLI, skill, plugin manifests, docs) is updated and released. For upgrading an
installed copy, see [INSTALL.md](../INSTALL.md#upgrading-ohmai).

## 1. Prepare the release branch

1. Create a `release/X.Y.Z` branch from the current `main`.
2. Bump the version to `X.Y.Z` everywhere the current version appears:
   - `cli/src/ohmai/__init__.py` (`__version__`)
   - the four plugin manifests: `plugin.json`, `.claude-plugin/plugin.json`, `.cursor-plugin/plugin.json`,
     `.grok-plugin/plugin.json`
   - `skills/ohmai/SKILL.md` (metadata version and the install commands)
   - `README.md` (status badge, status line, install and upgrade commands)
   - `INSTALL.md` (title, target version, install, validation and upgrade commands)
   - `docs/PLUGIN-PACKAGING.md` (`validate_plugin.py --tag`)
   - `docs/ROADMAP.md` where it names the current release
3. Update `pinned-tools.yaml` if a pinned external tool changes, and re-run the suites.
4. Add a `CHANGELOG.md` section for `X.Y.Z` and write the release notes for the GitHub Release.
5. Commit per passing step, with the repository's commit identity and trailers (see [AGENTS.md](../AGENTS.md)).

## 2. Required before merge

All of these must be done before the release PR is merged:

- **CI green on the PR**: tests on Python 3.10, 3.12 and 3.13, `ruff`, the wheel content check, the
  bare-install smoke test, and in the KiCad container the known-bad and golden suites with the pinned
  libraries.
- **Leak and hygiene review** of every new commit (diff and commit message) and of the release notes:
  no personal names (except the one kept in `NOTICE`), no email addresses other than the bot `noreply`
  address, no machine-local paths, no time zones or clock timestamps, and no private project names.
- **Independent review by a different AI model** than the one that wrote the change. It covers the diff
  since the last release and an overall look at the release (version consistency, changelog, release
  notes, docs). Every finding is fixed, or recorded with a reason, before merge.

## 3. Merge, tag, publish

1. Squash-merge the release PR into `main`.
2. Immediately create an annotated tag `vX.Y.Z` on the merge commit and push that tag.
3. Publish the GitHub Release for `vX.Y.Z` with the release notes. The `release` workflow builds the wheel
   and attaches it to the release.
4. Check that the post-merge CI on `main` and on the tag passed, and that installing from `@vX.Y.Z` gives
   `ohmai X.Y.Z`.

Push only the release branch and, once approved, the `vX.Y.Z` tag. Never push unrelated branches, and never
use `git push --all` or `git push --tags`.

## 4. No premature "released" wording

`README.md` and `INSTALL.md` may show the install commands for `X.Y.Z` while the release is prepared, but
they must not claim that `X.Y.Z` is released before the `vX.Y.Z` tag exists. Tag immediately after the
merge so the wording and the tag agree.

## 5. Upgrading an installed copy

- OhmAI itself: follow [INSTALL.md, Upgrading OhmAI](../INSTALL.md#upgrading-ohmai): install the new tag,
  then run `ohmai setup`, `ohmai doctor`, and in an existing project `ohmai lock`.
- Pinned external tools of a project: move a tier-1 pin with `ohmai upgrade <tool> <version>`, which runs
  the known-bad and golden suites before it updates `toolchain.lock.yaml`. Tier-2 helper ranges are an
  owner decision.
