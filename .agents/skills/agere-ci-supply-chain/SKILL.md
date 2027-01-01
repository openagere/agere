---
name: agere-ci-supply-chain
description: Git workflow, CI/GitHub Actions, and supply-chain pinning rules for Agere. Use when changing CI pipelines, GitHub Actions, dependency pinning, container images, pre-commit hooks, git workflow, or external binary downloads, including bumping the agere-tui pin and the Agere version.
metadata:
  display-name: Agere CI & Supply Chain
  short-description: Git, CI, and supply-chain pinning for Agere
  default-prompt: Use $agere-ci-supply-chain to follow Agere git, CI, and supply-chain conventions.
---

# Agere CI & Supply Chain

Conventions for git workflow, CI configuration, and supply-chain security in Agere.

## Startup import cost

CI gates cold-start module count via `agere/scripts/check_startup_import_cost.py` (budgets in `agere/scripts/startup_import_cost.agere.toml`).

- When a change touches imports or module structure on the path of `import agere`, the `agere` launcher (`agere.cli.launcher`) or `agere.app_server.stdio`, run `cd agere && uv run scripts/check_startup_import_cost.py` and confirm the count stays within budget.
- **Verify, do not bump.** An overshoot is a regression to investigate (lazy import, drop the dependency, defer the import) — not a reason to raise the budget. Only widen for a deliberate, PR-justified increase, and set to observed count + ~10% headroom, never the exact count.

## Git

- Never use `git commit --amend`, `git push --force`, or `git push --force-with-lease`.
- Always create new commits and push with a plain `git push`.
- Reconciling with the upstream of the current branch (e.g. push rejected because `origin/<current-branch>` advanced): rebase the current branch onto its upstream — do not merge the upstream branch into the current one, never force-push.
- Reconciling with the base branch (e.g. `origin/main`) once the PR is open: merge the base branch into the current branch — do not rebase, since rebasing rewrites already-pushed history and would require a force-push.
- Run git commands through `uv run` (e.g. `uv run git commit`, `uv run git push`) so pre-commit hooks resolve the project's venv — bare `git commit` fails pre-commit with `reportMissingImports` because pyright can't find third-party packages.

## CI / GitHub Actions

- Pin every `uses:` to a full **commit SHA** with an exact version comment: `uses: owner/action@<commit-sha> # vX.Y.Z`.
- Resolve to the commit, not the annotated-tag object: take the `refs/tags/vX^{}` line from `git ls-remote --tags`, or `gh api repos/<owner>/<repo>/git/refs/tags/<tag> --jq .object` peeled to a commit. Check with `git cat-file -t <sha>` → `commit`, not `tag`. Never pin a moving major tag (`v9`).

## Supply-chain pinning

Every external input to the build, CI, or install path must be pinned to an immutable identifier — never a mutable tag or an unverified download. Add a human-readable comment next to each pin.

- **Container images**: reference by `@sha256:<digest>`, never a bare tag (`:latest`, `:8`). Resolve the digest via the registry's `Docker-Content-Digest` header (`curl -sI -H 'Accept: application/vnd.oci.image.index.v1+json' <registry>/v2/<repo>/manifests/<tag>`). When the image lives inside a JSON matrix string, document the tag→digest mapping in an adjacent comment.
- **pre-commit hooks** (`.pre-commit-config.yaml`): pin every `rev:` to a full commit SHA with a `# vX.Y.Z` comment. Run `pre-commit autoupdate --freeze` to refresh, and resolve to the peeled commit ref (`refs/tags/vX^{}`), not the annotated-tag object — same rule as `uses:` above.
- **Build-system deps** (`pyproject.toml` `[build-system] requires`): pin `hatchling`, `hatch-vcs`, `editables` (and any addition) to exact `==` versions. These execute during source builds and are not covered by `uv.lock`.
- **External binary downloads** (e.g. `patchelf` in `scripts/ci/`): never pipe an unverified download straight into `tar`/`sh`. Download to a temp file, verify `sha256sum -c` against a known-good hash keyed by version (and arch when relevant), then extract. Hard-fail when no hash is registered for the requested version/arch so a bump forces updating the hash.

## The agere-tui pin

`scripts/ci/tui.lock` pins the external `agere-tui` release — version, release commit, and one SHA-256 per target archive — and the Agere version follows it, so a bump always touches the same seven files. Keep the pin on the release tag, never on remote `main`.

```bash
new=v0.0.9   # the agere-tui release you are moving to
old=v$(awk '$1 == "version" {print $2}' scripts/ci/tui.lock | tr -d '\r')
tui=../agere-tui   # a checkout of openagere/agere-tui
```

1. Resolve the tag and read what the bump brings in:

   ```bash
   git -C "$tui" fetch --tags origin
   git -C "$tui" rev-parse "$new^{commit}"
   git -C "$tui" log --oneline "$old..$new"
   git -C "$tui" log --oneline "$new..origin/main"   # main ahead of the tag?
   ```

2. Take the digests from the release and cross-check them against GitHub's own asset digests. Stop when the release has no `SHA256SUMS` or the two disagree:

   ```bash
   curl -fsSL "https://github.com/openagere/agere-tui/releases/download/$new/SHA256SUMS"
   curl -fsSL "https://api.github.com/repos/openagere/agere-tui/releases/tags/$new" \
     | grep -E '"name"|"digest"'
   ```

   Downloading one archive and running `sha256sum` on it settles a remaining doubt.

3. Update the seven files in the same commit:

   | File | What moves |
   | --- | --- |
   | `scripts/ci/tui.lock` | `version` without the `v`, `commit` = the tag's commit, the three per-target digests |
   | `pyproject.toml` | `[project] version` |
   | `agere/__init__.py` | `__version__` |
   | `uv.lock` | the `version` of the `name = "agere"` entry, nothing else |
   | `CHANGELOG.md` | a `## [X.Y.Z] - YYYY-MM-DD` entry naming the tag, its short commit and what the release changes |
   | `docs/upstream-vibe-comparison.md` | both the `vX.Y.Z` and the short-commit mentions |
   | `docs/reference/agere-commands.md` | the `**版本基准**` line |

4. Check whether the CLI surface moved before claiming it did not:

   ```bash
   git -C "$tui" diff --stat "$old..$new" -- \
     crates/agere-tui/src/cli.rs crates/agere-tui/src/mcp_command.rs \
     crates/agere-tui/src/mcp_command crates/agere-tui/src/config_command.rs \
     crates/agere-tui/src/config_command crates/agere-tui/src/commands
   ```

   Empty output means the flags, subcommands and the slash command registry are unchanged: the command reference keeps its list and the `agere-cli` skill needs no edit. Otherwise update both from the new `--help` and registry — a unit test fails when a slash command is missing from that skill.

5. Refresh the local binary, which is untracked and still the old release: `scripts/ci/download-tui.sh win32-x64 agere/_bin/agere-tui.exe` (`linux-x64`, `darwin-arm64` elsewhere).

6. Commit as `Bump the project and the agere-tui pin to X.Y.Z` and push.

Two things that make a bump look broken when it is not:

- `uv run` resolves the project before running anything. When the configured index rejects the request (a mirror answering 403), prefix `UV_DEFAULT_INDEX=https://pypi.org/simple uv run --no-sync …`.
- `uv.lock` can carry unrelated working-tree edits — an index switch rewrites every `source` and `url`. Stage only the version hunk instead of the whole file:

  ```bash
  sed '/^name = "agere"$/,/^version = /s/^version = ".*"$/version = "X.Y.Z"/' \
    <(git show HEAD:uv.lock) > /tmp/uv.lock.new
  git update-index --cacheinfo 100644,$(git hash-object -w /tmp/uv.lock.new),uv.lock
  ```
