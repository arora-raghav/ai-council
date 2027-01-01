# Local web UI: product brief

`ai-council ui` is a local, loopback-only page for starting council runs and reading their results. It is an
Operate surface: people come to finish a task, so precision, scanability and familiar controls matter more than
visual flourish.

## Users and jobs

- **Developer reviewing code or a design decision.** Starts a run against a repo and a few files, watches it
  finish, reads the recommendations and evidence, asks a follow-up.
- **Someone comparing models.** Puts a different vendor in each seat (the README's six-vendor council) to see
  where they disagree. Needs per-seat models and to know which provider keys are set before paying for calls.
- **Returning user.** Opens the UI to find an earlier run and re-read its answer. This is the most frequent visit.

## Problems with the previous UI (critique, 1440×730 viewport)

1. **Saved runs were below the fold.** The history list sat under a 12-field form, so the most frequent job
   (open an earlier run) needed scrolling. The detail pane sat empty beside it.
2. **One model box for all seats.** The CLI supports `--model analyst=... --model advocate=...`; the UI only had
   `all=`. The six-vendor demo could not be reproduced from the UI.
3. **Missing keys surfaced only after starting a run.** Nothing showed which providers were configured.
4. **The report hid its best parts.** No plain-language answer, no coordinator answer, no follow-up answers, no
   models per seat, no cost or token usage, no evidence or citations, no Devil's Advocate verdicts.
5. **Rough states.** No loading or empty states, errors shown with `alert()`, follow-up failures swallowed,
   status shown as raw identifiers (`needs_confirmation / none`), no dark mode.
6. **Keyboard and screen-reader gaps.** Runs were clickable `<div>`s; live progress was not announced.

Heuristic scores (0–4): status visibility 2, real-world language 2, control and exits 2, consistency 3, error
prevention 1, recognition over recall 2, efficiency 1, minimalism 3, error recovery 2, help 2: **20 of 40, poor**.

## Goals

- Runs are one click away: a persistent run list beside the content, newest first, filterable.
- A council editor with one row per seat (Analyst, Critic, Practical, Coordinator, Devil's Advocate, Explainer,
  plus Intake) and an "All seats" default; a one-click six-vendor council; model suggestions per provider; free text
  always allowed.
- Before starting, show the exact models each seat will use (resolved by the same code path as the CLI) and which
  of them lack an API key, with the environment variable to set.
- A settings view: theme (system, light, dark), density, report section order and which sections start
  expanded, all remembered in this browser only; and a provider table showing whether each key is set.
- A report view that leads with the answer, then recommendations with evidence, disagreements, objections,
  follow-ups and usage.
- Clear empty, running, error and done states; keyboard and screen-reader friendly; works from 360 px up.

## Non-goals

- No server-side settings, accounts or remote access. Loopback, Host check and CSRF stay as they are.
- No build step, CDN or runtime network assets. CSS, JS and one OFL font ship as package data.
- Composing custom specialist roles and comparing runs stay CLI features for now.

## Success criteria

- The six-vendor council from the README can be set up and started from the UI in under a minute.
- A user can tell, before starting, which seats will fail for a missing key and what to set.
- No API response, page or log contains key material (tested).
- Existing API stays backward compatible; all existing tests pass.

## Second pass: product redesign

Feedback on the first pass: functional, but it read as a bare developer tool rather than a product. The second
pass keeps every function and all product facts, and treats the first look as the anti-reference.

### Direction

- **World:** a deliberating chamber. Seats, a presiding coordinator, evidence on the record.
- **Signature element:** a hemicycle (parliament seating chart) drawn in SVG. Arc seats follow pipeline order,
  the Coordinator presides from a brass chair at the centre, and each seat takes its model maker's colour. It is
  the hero on Home, the live preview on New run and the council card on each report.
- **Palette:** deep "bench green" chamber (`#0f3a2f`), brand green `#1b5a48` (dark theme `#6cc4a1`) for actions,
  brass `#a9781f` / `#d9a94a` reserved for verified evidence and drafts, a cool paper ground (`#f3f5f3`, dark
  `#0b1210`) and eight vendor hues. Status colours are never the only signal; each badge has an icon and words.
- **Type:** Schibsted Grotesk (variable, OFL, vendored in `web/fonts/`) for all text; the system mono for model
  IDs, paths and environment variables.
- **Motion:** one seat-in sequence on the Home chamber, list stagger and toast slide-in. All disabled under
  `prefers-reduced-motion`.

### Information architecture

An app shell with a left rail (top bar under 1024 px, four tabs under 600 px) and hash routes, so back and
forward work:

| Route | Purpose |
| --- | --- |
| `#/` Home | What the council does and how: hero chamber, the seven-step pipeline, seats and vendors, trust features (citation checks against the snapshot, blind critique, Devil's Advocate, local-only), and the saved runs. |
| `#/runs`, `#/runs/<id>` | Searchable, filterable run list; report with the answer first, ordered collapsible sections, council and evidence aside, live progress while running. |
| `#/new` | Question, depth and preset; a row per seat with key status; a summary card with a live preview chamber that marks seats missing a key. `#/new?demo` loads the six-vendor council. |
| `#/settings/*` | API keys, appearance (theme, density, report layout), run defaults and storage. |

### Saving API keys

Keys can now be entered in Settings. The rules:

- Accepted only by `POST /api/credentials` on the loopback server, with the CSRF token and Host check.
- Stored in `credentials.json` in the AI Council home (`AI_COUNCIL_HOME`, default outside the repo), written
  atomically with mode 0600 in a 0700 directory; symlinked files are refused.
- Never returned by any endpoint, never logged and never rendered back, not even the last characters. The UI shows
  only "Saved" and when.
- Environment variables win. Precedence: the provider's own variables, then `AI_COUNCIL_API_KEY`, then the saved key.
  The API transport reads saved keys, so runs started from the CLI or the UI both use them.
- "Test" calls the provider's model-list (or key-info) endpoint, which costs no tokens, and reports only
  accepted, rejected or unreachable.

### Adding providers

Settings → API keys has an **Add provider** dialog (native `<dialog>`: focus moves in, Escape or Cancel closes
and returns focus to the button). Two modes:

- **Known provider:** OpenAI-compatible APIs the transport routes by prefix (xAI, Fireworks, Cerebras, Perplexity),
  with an optional key. Adding one only shows it in the list; routing does not depend on it.
- **Custom endpoint:** name, ID (the model prefix, auto-derived from the name, lowercase `[a-z0-9-]`, no clash with
  built-in prefixes or their key variables), base URL (`https://`, or `http://` for loopback only; no credentials,
  query or fragment), API style (OpenAI or Anthropic), optional example model and key. A live line shows the model
  prefix and key variable (`<ID>_API_KEY`).

Definitions live in `providers.json` beside `credentials.json`, written the same way (atomic, 0600, 0700 folder),
and hold no secrets. Custom rows can be edited (not the ID) and removed; removing a provider also removes its saved
key, after an inline confirmation. Custom endpoints never receive `AI_COUNCIL_API_KEY`.

## Screenshots

`docs/design/web-ui/`: `before.jpg` (the original UI), `home.jpg`, `home-dark.jpg`, `run-detail.jpg`,
`running.jpg`, `new-run.jpg`, `settings-keys.jpg`, `narrow-home.jpg` and `narrow-settings-dark.jpg` (390 px), `add-provider.jpg` and `custom-provider.jpg`.
All taken against a local test server with copies of the demo runs and a fake transport (no model calls).
