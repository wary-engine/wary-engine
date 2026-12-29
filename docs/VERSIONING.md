# Versions and prereleases

Wary uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html):
`MAJOR.MINOR.PATCH`, with a prerelease label when a build is being tested.

For example, **`v1.0.0-alpha.24`** targets version `1.0.0`. `alpha.24` identifies
its prerelease sequence. Alpha builds may change behavior or interfaces as
testing progresses; the stable release is `v1.0.0`.

| Label | Meaning |
| --- | --- |
| `v1.0.0-alpha.24` | An alpha prerelease targeting `1.0.0` |
| `v1.0.0-alpha.25` | A subsequent alpha package, including fixes from testing |
| `v1.0.0-rc.1` | A release candidate for `1.0.0` undergoing final qualification |
| `v1.0.0` | The accepted stable V1 release |
| `v1.0.1` | Backward-compatible fixes after `1.0.0` |
| `v1.1.0` | Backward-compatible functionality added to V1 |
| `v2.0.0` | A new major release with incompatible public-interface changes |

Testing the same package on another machine keeps its version. A changed
distributed package receives a new version, including documentation-only
revisions. Previously issued packages remain identifiable by their original
version and checksum.

Beta and release-candidate labels may be used for later testing stages. A
prerelease sorts before its corresponding stable release; releasing an alpha
does not release the stable version it targets.

Python tools display prereleases using [Python's package-version notation](https://packaging.python.org/en/latest/specifications/version-specifiers/#pre-releases).
For example, `1.0.0a24` and `v1.0.0-alpha.24` (or `1.0.0rc1` and `v1.0.0-rc.1`) identify the same
Wary prerelease. Include the kit filename or package version when reporting an
issue.

## Upgrading in place

On Windows, any running `wary serve` process (including one launched by `wary database autostart`) holds a file lock on `.venv\Scripts\wary.exe`; upgrading the wheel while the reader is running can fail with `WinError 32` and leave a partial `~ary` folder behind. Always upgrade in this order:

1. Stop `wary serve` before running `pip`. On Windows, run `Stop-ScheduledTask -TaskName "Wary Services"` (if autostart is enabled) **and** stop any remaining `wary.exe` / `wary serve` process (builds before `alpha.56` leave the reader running after `Stop-ScheduledTask`). On macOS/Linux, stop the user service or manually launched reader.
2. If upgrading from `alpha.47` or earlier, uninstall the legacy `wary` distribution from your Wary `.venv` first (`python -m pip uninstall -y wary`) before installing `wary-engine` so only one distribution owns `wary/` (if both were installed together, uninstall both first).
3. Install the new wheel into your Wary `.venv` (`pip install --upgrade "wary-engine[local]==1.0.1"` from PyPI or `pip install --upgrade "dist/wary_engine-1.0.1-py3-none-any.whl[local]"` from a release ZIP) and confirm `wary --version` prints `wary 1.0.1`. If a prior interrupted upgrade left `~ary*` directories in `site-packages`, delete them and re-run with `--force-reinstall --no-deps`.
4. Refresh skills and client bindings (`wary setup --install-skills` and `wary connect --register-hook`; pass `--client all` on multi-client machines; Antigravity: `wary connect --client antigravity`; unmodified retired skills are cleaned up automatically while user-customized skills are preserved, and stale config models are flagged).
5. Restart services (`wary database autostart`, and on Windows `Start-ScheduledTask -TaskName "Wary Services"`, or restart `wary serve` directly for external Neo4j). Skip `init-embeddings`, screening setup, and `database start --home` on an existing install.
