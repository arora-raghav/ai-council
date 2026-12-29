# Architecture

AI Council is a bounded, read-only, text-only multi-model orchestration pipeline built on Python 3.12+ and LangGraph. It separates **epistemic protocol enforcement**, **context snapshotting**, **durable operation accounting**, **transport**, and **static reporting** into focused modules under `src/ai_council/`.

## Module Layout

| Module | Responsibility |
|---|---|
| `src/ai_council/cli.py` | Unified `ai-council` CLI (`run`, `view`, `setup`), interactive console intake, and safe exception boundary. |
| `src/ai_council/config.py` | JSON configuration loading, role/model validation, UTF-16 budget checks, and CLI precedence resolution. |
| `src/ai_council/source_pack.py` | Explicit context-file allowlisting, symlink/reparse-point safety checks, SHA-256 snapshotting, and line-level citation verification. |
| `src/ai_council/prompts.py` | Read-only rules, evidence contract, and prompt builders for intake, specialists, coordinator, devil's advocate, explainer, and follow-ups. |
| `src/ai_council/validation.py` | JSON reply parsing, blind rotated peer-view generation, mandatory `weakness` enforcement, and schema/citation checks. |
| `src/ai_council/ledger.py` | Fail-closed `RunLedger` managing `run.lock`, atomic `state.json` persistence, thread uniqueness, and operation states. |
| `src/ai_council/orchestrator.py` | LangGraph `StateGraph` execution loop (`run_council`), intake, devil's advocate, explainer, and follow-ups. |
| `src/ai_council/transports/` | Narrow `LLMTransport` protocol (`base.py`), stateless HTTP `ApiTransport` (`api.py`), and optional `AmpTransport` (`amp.py`). |
| `src/ai_council/report_md.py` | Deterministic `report.md` writer derived from `state.json`. |
| `src/ai_council/view.py` | Zero-JS, zero-network static HTML renderer (`report.html`, `index.html`, `decisions.md`). |
| `src/ai_council/workspace.py` | Cross-platform user data directory (`AI_COUNCIL_HOME`, XDG, macOS Application Support, Windows `%LOCALAPPDATA%`) and Amp origin validation. |

---

## LangGraph State Machine & Round Lifecycle

`orchestrator.py` compiles a local-only LangGraph `StateGraph` (with LangSmith tracing explicitly disabled via environment variables and `tracing_context(enabled=False)`):

1. **Preflight (`brief`)**: Sends a task-free prompt to the `coordinator` thread confirming the tool-free, read-only contract (`{"ready": true}`) before any task or source text is transmitted.
2. **Optional Intake (`intake-1`, `intake-2`)**: Runs *before* the council graph and outside both call/total timeouts. The intake agent asks up to 5 clarifying questions (plus up to 3 follow-ups if the user provides custom answers) and recommends a reasoning depth (`low`, `medium`, or `high`) when `reasoning: "auto"`.
3. **Parallel Specialists (`iteration-{n}-{role}`)**: Fans out to the three specialist roles (`analyst`, `critic`, `practical`, or custom role IDs) with `max_concurrency=3`. Each specialist maintains its own isolated `thread_id` and conversation history. If one specialist fails, its siblings are allowed to settle and persist their completed replies before the fan-in rejects synthesis.
4. **Coordinator Synthesis (`iteration-{n}-coordinator`)**: Aggregates specialist outputs, evaluates all host validation errors, and synthesizes 3–6 structured recommendations (`propose`, `verify_first`, or `reject`) referencing exact specialist finding IDs and verbatim evidence citations.
5. **Conditional Loop (`next_round`)**: Continues until `complete: true` with zero host validation issues, or stops at `iteration_limit` (`ROUNDS[level]`, capped by `--max-iterations` in `1..3`).
6. **Devil's Advocate (`advocate`)**: When enabled and `rounds > 1`, runs *after* round `rounds - 1` and *before* the final round. It receives only the coordinator's draft summary, answer, recommendations, and unresolved list—never the specialist discussion—and raises 1–3 high-impact objections (`objection-1..3`) that the coordinator must explicitly `accept` or `reject` in the final round.
7. **Explainer (`explainer`)**: Runs after the council graph settles and outside `total_timeout`, producing `plain_answer`, `example`, and `next_step`. A failure in the explainer is recorded as a non-fatal note and never invalidates a completed council decision.

---

## Blind Rotated Peer Critique & Mandatory Weakness

To counter position bias and authority/brand anchoring across rounds:

- **Author Blinding (`validation.py:peer_view`)**: In iterations `> 1`, each specialist's findings are stripped of their role names and relabeled sequentially (`F1`, `F2`, ...). `named_responses` maps those anonymized labels back to the real specialist finding IDs (`analyst-1`, `critic-2`, etc.) after the call completes.
- **Rotated Presentation Order**: `peer_view` rotates the starting specialist by reader index and reverses peer order on odd iterations so every specialist's findings appear first to exactly one peer.
- **Mandatory `weakness` Field**: Under leveled reasoning (`low`/`medium`/`high`), `check_reply(..., every_peer=True)` requires every specialist to assess **every** peer finding (`support`, `challenge`, or `uncertain`) and populate a non-empty `weakness` field—even when the verdict is `support`.
- **Structured Disagreements**: `check_disagreements` records up to 3 unresolved or material disagreements (`topic`, `positions`, `chosen`, `settle`) so the final report surfaces real tradeoffs rather than smoothing them over.

---

## SHA-256 Context Snapshot & Line-Level Citation Grounding

`source_pack.py` guarantees that every file citation is grounded against immutable bytes captured at run start:

1. **Explicit File Selection**: `--repo` alone never scans a directory. Callers must pass explicit relative paths (`--context path/to/file.py`) matching an approved engineering-text extension (`CONTEXT_EXTENSIONS` / `CONTEXT_FILENAMES`). With `--git-diff` or `--git-base`, changed files go through the same screening, refused files are also left out of the patch text, and a branch review reads files from the head commit rather than the checkout. Secret-named files (`.env*`, `*secret*`, `*token*`, `.pem`, `.key`, etc.) and data-export-like filenames are rejected.
2. **POSIX-Safe Symlink & Junction Screening**: `_no_links` and `_no_links_relative` reject symbolic links, Windows reparse points/junctions, and `..` traversal inside `--repo` and `--run-dir` (using `lstat`, `os.O_NOFOLLOW`, and `realpath` containment checks), while allowing OS-managed POSIX root/temp mount aliases such as `/var -> private/var` and `/tmp -> private/tmp` on macOS/Linux.
3. **UTF-16 Budget & Domain-Separated Snapshot Hash**: Selected files are copied verbatim under `source/`, rendered into numbered line packs (`01-analyst.txt`, etc.) bounded by `MAX_CONTEXT_PACK_UTF16_UNITS = 60_000` (and `MAX_TOTAL_BYTES = 8_000_000`), and hashed with `SHA-256` using the domain tag `b"amp-explicit-text-context-v1\0"` and 8-byte big-endian length framing over sorted paths.
4. **Verbatim Evidence Verification (`validate_evidence`)**: When context files are present, every specialist finding and coordinator recommendation must include 1–5 evidence objects (`path`, `start_line`, `end_line`, `quote`). The host re-reads the copied file under `source/`, verifies its SHA-256 and physical line count against `manifest.json`, limits spans to `<= 40` lines, and requires `quote` to be an exact contiguous substring of `lines[start_line - 1 : end_line]`.

---

## Fail-Closed `RunLedger`

`ledger.py` prevents duplicate paid calls, silent state corruption, and inconsistent resumes:

- **Exclusive Process Lock**: `RunLedger.create` and `RunLedger.resume` acquire `run.lock` with `os.O_CREAT | os.O_EXCL`, blocking concurrent writers in the same run directory.
- **Atomic Persistence**: `save_json` writes UTF-8 JSON to a sibling `.tmp` file and atomically swaps it via `Path.replace`.
- **Operation Lifecycle (`started` -> `done` | `rejected` | `unknown`)**: Before invoking `LLMTransport.invoke`, `begin_operation` persists `{"role": role, "status": "started"}`. On success, `complete_operation` records `status: "done"`, `reply`, `usage`, `model`, and updates `conversations[role]`. `fail_operation` marks a call the provider refused or never received (`TransportRejectedError`) as `rejected`, and any other timeout, cancellation, or error as `unknown` (recording `error_detail` only for safe transport exceptions).
- **Fail-Closed `--resume`**: `RunLedger.resume` verifies that `configuration`, `snapshot_sha256`, `models`, `max_iterations`, and `amp_url` match `manifest.json`. `rejected` operations are released and called again. If any council operation is `started` or `unknown`, resume refuses blind retry until the operator runs `ai-council recover --retry-unknown`; both kinds of release are recorded in `recovery_attempts`.
- **Thread Isolation**: `record_thread` enforces a strict 1:1 mapping between each role and its `thread_id`.

---

## `LLMTransport` Boundary

`src/ai_council/transports/base.py` defines a narrow async protocol:

```python
class LLMTransport(Protocol):
    async def invoke(self, request: TransportRequest) -> TransportResponse: ...
```

- **Prompt Budget Guard**: `check_prompt_budget` rejects any prompt exceeding `MAX_SDK_PROMPT_UNITS = 140_000` UTF-16 code units before a network or subprocess call is made.
- **`ApiTransport` (`transports/api.py`)**: Uses `httpx.AsyncClient` (`follow_redirects=False`) to call Anthropic (`/v1/messages`) or OpenAI-compatible (`/v1/chat/completions`) endpoints for `anthropic/`, `openai/`, `openrouter/`, `google/`, `ollama/`, or custom `--base-url` targets. Sends no `tools` schema, rejects responses containing `tool_use` or `tool_calls` and replies cut off at the output limit, checks that every model has a key before the first call, bounds each call by its whole duration, retries only HTTP 429 (twice at most), persists multi-turn history locally in `state.json` (`conversations[role]`), and never logs or stores API keys.
- **`AmpTransport` (`transports/amp.py`)**: Installed via optional extra `pip install "ai-council-cli[amp]"`. Lazily imports `amp_sdk`, isolates subprocess environment variables to an explicit OS/proxy/TLS allowlist, passes a strict tool-disabled settings file (`amp.tools.disable: ["*"]`, all MCP/permissions rejected), verifies `system/init` exposes `tools == []` and `mcp_servers == []`, and confirms the executed model via read-only `amp threads export`.

---

## Static Zero-JS Reports (`view.py` & `report_md.py`)

Both `report.md` and `report.html` (plus `index.html` and `decisions.md` across a runs root) are derived deterministically from `state.json`:

- **Content Security Policy**: `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">` — zero JavaScript, zero network requests, zero external fonts or images.
- **Untrusted Output Sanitization**: Strips ASCII control characters and Unicode bidi-override characters (`U+202A`–`U+202E`, `U+2066`–`U+2069`), HTML-escapes all values, neutralizes Markdown links/images in `_inline`, and escapes Markdown special syntax in `decisions.md`.
