# Contributing to Wary Engine

Thank you for helping improve Wary Engine. Because this repository manages private local conversational archives, contributions follow a few straightforward engineering and safety standards.

## Reporting Bugs and Friction

- Use the [Bug Report template](https://github.com/wary-engine/wary-engine/issues/new?template=bug_report.yml) and include `wary --version`, your OS, install route, AI client(s), and exact steps to reproduce.
- **Never** paste API keys, passwords, private `screen.txt` rules, or raw confidential transcripts into a public issue.
- For security vulnerabilities, do **not** open a public issue. Follow [SECURITY.md](SECURITY.md) and use [GitHub Private Vulnerability Reporting](https://github.com/wary-engine/wary-engine/security/advisories/new).

## Pull Request Workflow

1. **Open an issue first** for new features, schema changes, CLI surface changes, or multi-file refactors so scope and boundaries align before writing code. Small, self-contained bug fixes and documentation corrections can go straight to a PR.
2. **Keep changes focused and cross-platform:** Wary Engine targets Python 3.11+ on Windows, macOS, and Linux. Preserve clean path handling and avoid OS-specific assumptions outside dedicated host adapters.
3. **Run the offline test suite** before opening a PR:

```bash
pip install -e ".[dev]"
python -B -m pytest -v
```

4. **Check for accidental secret or data leakage** before pushing:

```bash
python scripts/check_no_push.py --target .
```

## Non-Negotiable Architecture Boundaries

All contributions must preserve the invariants documented in [docs/PRINCIPLES.md](docs/PRINCIPLES.md) and [SECURITY.md](SECURITY.md):

- **Read-only loopback reader:** `wary serve` binds to `127.0.0.1` / `::1` / `localhost` only and registers zero write or delete tools for AI chat clients.
- **Verbatim proof in code:** Evidence quotes are sliced mechanically from byte-pinned sources (`SpanRefused` on out-of-bounds spans); never replace verified slices with paraphrased model summaries.
- **Fail-closed screening & zero telemetry:** Local screening rules fail closed on error; Wary Engine ships with zero outbound telemetry (`GRAPHITI_TELEMETRY_ENABLED=false`).
- **Real-shaped test cases, no private data:** Keep test fixtures synthetic-free where practical or narrowly scoped to public-safe reproduction inputs, never real personal or confidential archives.

## Licensing and Trademarks

By submitting a contribution to this repository, you agree under Section 5 of the [Apache License, Version 2.0](LICENSE) that your contribution is licensed under the Apache License, Version 2.0, without any additional terms or conditions, unless you explicitly state otherwise.

As noted in [NOTICE](NOTICE), the Apache-2.0 license does not grant rights to use the `"Wary Engine"` trade name or the Herodian oil-lamp marks beyond reasonable and customary use in describing the origin of the work.
