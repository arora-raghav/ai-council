# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2027-01-02

### Security
- Git reviews no longer send the changed lines of refused files (`.env`, `*.pem`, ...) to model providers. They were listed as skipped, but their contents were still in the patch.
- The web UI refuses requests with a foreign `Host` header (DNS rebinding).

### Added
- `ai-council findings` lists, filters and sorts a saved run's findings; `--verify-citations` checks each quote against the hashed snapshot (`exact`, `approximate`, `missing`, `stale` or `invalid`).
- Every run writes `report.json` next to the Markdown and HTML reports. `--sarif` and `ai-council report` also write SARIF 2.1.0.
- Token, latency and estimated cost reporting per call, per role and for the whole run.
- Presets (`--preset`, `ai-council presets`) and custom read-only specialist roles (`--role`, `ai-council roles`).
- Git diff reviews: `--git-diff`, `--git-base` and `--git-head`.
- `ai-council history` lists and compares saved runs, and prepares a verified rerun.
- `ai-council bundle` exports and verifies a sanitized `.zip` of a run, with optional HMAC signing.
- `ai-council batch` runs, compares and schedules batches of reviews.
- `ai-council ui` starts a local web UI on a loopback address for running and browsing reviews.
- README: an animated walkthrough of the local web UI (`docs/assets/web-ui.gif`), shown before the CLI demo.
- Project site on GitHub Pages (https://arora-raghav.github.io/ai-council/): the web UI's home page with install steps, and the two demo runs as read-only reports. Built by `scripts/build_site.py` from sanitized demo data in `site/demo-runs/` and deployed by `.github/workflows/pages.yml`.
- Per-seat sign-in backends: a seat whose model is `amp/<provider>/<model>` (e.g. `--model critic=amp/anthropic/claude-sonnet-4-6`) runs in your Amp workspace while the other seats use their API keys. The Amp SDK path is the existing zero-tool Amp transport, and any tool use in a reply fails the call. Missing SDK, CLI, workspace or sign-in is reported before the first call. `--transport amp` is unchanged; combining it with `amp/` prefixes is refused.
- `GET /api/backends` (CSRF- and Host-checked) and a Settings → Sign-ins section: installed, workspace, signed in (from `amp account list --json`, keeping only whether an account exists) and the command that fixes each. New run shows a badge per sign-in seat and warns before starting when one is not ready. `ai-council setup --show` prints the same readiness.
- Usage: calls made through a sign-in backend are marked `cost_status: "subscription"` and counted in `subscription_calls`; they are never priced as $0, and a run made only of such calls has `cost_availability: "subscription"`.
- Claude (Agent SDK) and GitHub Copilot (Copilot SDK) sign-ins were evaluated and are not offered; the README and Settings say why.
- Providers: xAI (`xai/`), Fireworks (`fireworks/`), Cerebras (`cerebras/`) and Perplexity (`perplexity/`) are routed by the API transport. Settings has an "Add provider" dialog for these and for custom OpenAI- or Anthropic-compatible endpoints (`providers.json`, no secrets; key in `<ID>_API_KEY`), usable from the CLI as `--model role=<id>/<model>`. New endpoints: `POST /api/providers/add`, `/api/providers/update`, `/api/providers/remove` (CSRF- and Host-checked).
- The local web UI is redesigned as a product: a Home page that explains the council, a run list and reports, a New run page with a live seating-chart preview, and Settings. Light and dark themes, a vendored OFL font (Schibsted Grotesk), and a stricter CSP (`style-src 'self'`, CSS and JS served as package files).
- API keys can be saved from the web UI's Settings (`GET/POST /api/credentials`, `POST /api/credentials/remove`, `POST /api/credentials/test`). Keys are stored in `credentials.json` in the AI Council home with mode 0600, are never returned or logged, and environment variables take precedence. The API transport uses saved keys. "Test" calls a free model-list endpoint.
- The local web UI has a redesigned layout: a run list beside the report, a council editor with a model per seat and a one-click six-vendor council, light and dark themes, density and report-layout settings (stored in the browser), and a provider key panel that shows only whether each key is set. New endpoints: `GET /api/providers` and `POST /api/preview` (resolves a new-run form without starting it; CSRF-protected).
- The web UI report shows the plain-language answer, follow-up answers, evidence, objection verdicts, models per seat and usage.
- `ai-council recover` shows what blocks a saved run, and on request allows another attempt (`--retry-unknown`) or clears a stale lock (`--clear-lock`).
- `--model all=provider/model` sets every role and helper; the web UI has the same field.
- `ai-council findings --fail-on <severity>` for CI: exit 3 when a finding is that severe, 2 when the run is unfinished.
- Specialists and the coordinator are asked for severity, confidence and category, so findings and SARIF levels are populated.
- More source extensions are accepted as context (Ruby, PHP, Swift, Kotlin, Scala, Lua, Dart, Elixir, Vue, Svelte, Protobuf, GraphQL and others).

### Changed
- HTTP 429 is retried up to twice. Calls a provider refused are recorded as `rejected` and made again on `--resume`.
- Missing API keys are reported before the run starts, and HTTP 401, 402, 404 and 429 errors say what to check.
- The per-call timeout covers the whole call, not each network read.
- `batch schedule-run-due` writes to `<runs-root>/<schedule>` and exits 2 when a target fails.

### Fixed
- `--git-base`/`--git-head` reviews snapshot files from the head commit instead of whatever is checked out.
- `--git-diff` works when `--repo` is a subdirectory, and ignores `color.ui=always`.
- Replies cut off at the output limit are refused instead of being repaired and accepted.
- `batch compare`, `schedule-list`, `schedule-enable`, `schedule-disable` and `schedule-run-due`, which did not work from the CLI.
- `history rerun` accepts model overrides for intake, advocate and explainer.
- The estimated Claude Opus 4.6 cost used an outdated price.

## [0.2.2] - 2026-12-28

### Added
- Built-in `ApiTransport` routes for `groq/`, `deepseek/`, `mistral/`, and `together/` (`#4`).
- `ai-council completions <bash|zsh|fish>` command generating static shell completion scripts for both `ai-council` and `ai-council-cli` (`#5`).

### Fixed
- Context-free runs (`has_context=False`) now enforce `evidence == []` clearly in `validation.py` and omit misleading context/citation placeholders in `prompts.py`.
- Removed the contradicting substring instruction from `coordinator_prompt` when `has_context=True`, explicitly listed blind peer finding IDs (`finding_id`), and set dynamic `"complete"` examples and required-list reminders.
- Made `parse_reply` resilient to surrounding prose and unescaped inner `"` or control characters when quoting code snippets.
- Included the requested `model` identifier in non-2xx `ApiTransport` HTTP error diagnostics while keeping secrets and response bodies suppressed.
- Handled `BrokenPipeError` cleanly in `ai-council completions` and updated `README.md` completion setup instructions to `eval "$(...)"` and `ai-council-cli.fish` for macOS `bash 3.2` / `zsh` / `fish` compatibility (`#6`).

## [0.2.1] - 2026-12-27

### Changed
- Renamed the PyPI distribution package to `ai-council-cli` while keeping `ai_council` as the import package and `ai-council` as the primary CLI command.
- Updated `pyproject.toml` with PyPI metadata (`keywords`, `classifiers`, `project.urls`) and updated `README.md`, `docs/architecture.md`, and `AmpTransport` install hints to reference `ai-council-cli`.

### Added
- Exposed `ai-council-cli` as a console script alias alongside `ai-council` so `uvx ai-council-cli` works out of the box.
- Added `.github/workflows/publish.yml` to build, verify (`ruff`, `pytest`, `twine check`, and isolated wheel smoke tests), and publish releases to PyPI via OIDC Trusted Publishing.

## [0.2.0] - 2026-12-26

### Added
- Cross-platform `src/ai_council/` Python package with `pyproject.toml` and unified `ai-council` CLI entrypoint (`run`, `view`, `setup`).
- Narrow async `LLMTransport` protocol (`src/ai_council/transports/base.py`) and zero-bloat `ApiTransport` (`src/ai_council/transports/api.py`) supporting OpenAI, Anthropic, Google Gemini, OpenRouter, local Ollama, and custom `--base-url` endpoints.
- Optional `[amp]` extra (`pip install "ai-council[amp]"`) isolating `AmpTransport` (`src/ai_council/transports/amp.py`) so core installations have no vendor SDK lock-in.
- Cross-platform user data directories in `src/ai_council/workspace.py` (`AI_COUNCIL_HOME`, `$XDG_DATA_HOME/ai-council`, `~/Library/Application Support/ai-council`, `%LOCALAPPDATA%\AI-Council`).
- Modular architecture split from the legacy monolith into `cli.py`, `config.py`, `source_pack.py`, `prompts.py`, `validation.py`, `ledger.py`, `orchestrator.py`, `report_md.py`, `view.py`, `workspace.py`, and `transports/`.
- Multi-OS GitHub Actions CI matrix (`ubuntu-latest`, `macos-latest`, `windows-latest` across Python `3.12` and `3.13`) running `ruff`, `pytest`, and an offline `--prepare-only` smoke test.
- Community health and documentation files: overhauled `README.md`, `docs/architecture.md`, `docs/windows-enterprise.md`, `docs/github-growth-checklist.md`, `CONTRIBUTING.md`, `SECURITY.md`, `CHANGELOG.md`, and `.github/` issue/PR templates.

### Changed
- Fixed POSIX ancestor-symlink checks in `source_pack.py` and `config.py` so OS-managed mount aliases (e.g., `/var -> private/var` and `/tmp -> private/tmp` on macOS/Linux) work cleanly while repo-relative symlinks and Windows reparse points remain blocked.
- Replaced non-standard default model IDs with public defaults (`anthropic/claude-sonnet-4-6`, `google/gemini-2.5-pro`, `anthropic/claude-opus-4-6`, `openai/gpt-5`) across `config.py` and `examples/council.example.json`.
- Relocated Windows PowerShell/CMD helpers (`Start AI Council.cmd`, `run.ps1`, `setup.ps1`) under `launchers/` and updated them to support both `--transport api` and optional `[amp]`.

### Security
- Enforced `follow_redirects=False` and `tool_use`/`tool_calls` rejection in `ApiTransport`, while preserving zero-JS `CSP: default-src 'none'` static HTML sanitization in `view.py` and credential-path screening in `source_pack.py`.

## [0.1.0] - 2026-12-21

### Added
- Initial Windows/Amp-coupled prototype with blind rotated peer critique, Devil's Advocate pass, SHA-256 line-level citation grounding, fail-closed `state.json` accounting, and static HTML decision log.
