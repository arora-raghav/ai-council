# Security Policy

## Supported Versions

| Version | Supported |
|---|---|
| `0.3.x` (`main`) | Yes |
| `< 0.3.0` | No (upgrade to `0.3.0`+) |

## Security Model & Safeguards

AI Council is designed to review engineering designs and selected source files with strict host-side boundaries:

### 1. Read-Only, Text-Only Execution
- Reviewer, coordinator, intake, advocate, and explainer models never receive tool definitions, shell execution, filesystem write access, or web browsing.
- `ApiTransport` (`src/ai_council/transports/api.py`) sends no `tools` schema, disables HTTP redirects (`follow_redirects=False`), and rejects responses containing `tool_use` or `tool_calls`.
- `AmpTransport` (`src/ai_council/transports/amp.py`) passes a tool-disabled settings profile (`amp.tools.disable: ["*"]`, rejecting MCP servers and tool permissions), verifies `tools == []` and `mcp_servers == []` on `system/init`, and isolates child environment variables to `_OS_ENV_NAMES`.
- LangGraph execution in `src/ai_council/orchestrator.py` explicitly disables LangSmith telemetry.

### 2. Explicit Context Selection & Credential-Path Exclusions
- `--repo` alone never traverses or indexes a repository. Only explicitly named `--context` relative paths with approved text extensions (`CONTEXT_EXTENSIONS` / `CONTEXT_FILENAMES` in `src/ai_council/source_pack.py`) are read.
- `source_pack.py` rejects:
  - Secret- and credential-named paths (`.env*`, `.ssh`, `.aws`, `.azure`, `.kube`, `*credentials*`, `*secrets*`, `*passwords*`, `*tokens*`, `*api_key*`, `*private_key*`, `id_rsa`, `id_ed25519`).
  - Data-export-looking filenames (`*exports*`, `*dumps*`, `*records*`, `*payroll*`, and structured data files matching customer/account/transaction/employee/HR terms).
  - Parent traversal (`..`), Windows device names, binary/control-byte files, symbolic links inside `--repo` or `--run-dir`, and Windows NTFS junctions/reparse points (`lstat`, `os.O_NOFOLLOW`, and `os.path.realpath` containment checks).
- **Operator responsibility:** Filename screening is defense-in-depth, not content-based secret scanning. Never pass files containing secrets, private keys, or regulated customer/HR data via `--context` or `--prompt`.

### 3. Non-Echoing Secret Handling
- `src/ai_council/config.py` validates model IDs and transport settings only; it never reads or stores provider credentials.
- `ApiTransport` (`src/ai_council/transports/api.py`) reads API keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY`, `AI_COUNCIL_API_KEY`) strictly in memory at request time. Keys are never written to `manifest.json`, `state.json`, `report.md`, or `report.html`.
- `TransportError` and `ConfigurationError` boundaries in `src/ai_council/transports/` and `src/ai_council/cli.py` suppress raw HTTP response bodies, headers, and SDK/CLI stderr diagnostics so secrets or private prompt payloads are never echoed on failure.

### 4. Zero-JS Static HTML Reports
- `src/ai_council/view.py` generates `report.html` and `index.html` with `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'` — zero JavaScript, zero network fetches, and zero external fonts or images.
- All untrusted model outputs saved in `state.json` are sanitized before rendering: ASCII control characters and Unicode bidirectional override characters (`U+202A`–`U+202E`, `U+2066`–`U+2069`) are stripped, HTML entities are escaped, and Markdown links/images are neutralized.

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities.

Instead, report vulnerabilities privately via either channel:

1. **GitHub Security Advisories (preferred):**
   Open a private report at `https://github.com/arora-raghav/ai-council/security/advisories/new`.
2. **Email:**
   Send details (affected version, reproduction steps, and impact) to **arora_raghav@live.com** with `[SECURITY] ai-council` in the subject line.

We will acknowledge receipt within 72 hours and coordinate a fix and disclosure timeline before any public advisory is published.
