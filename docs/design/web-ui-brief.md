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
- No key entry in the UI: keys stay in environment variables, and the UI reports only set or missing.
- No build step, CDN or third-party assets: inline CSS and one JS file, as before.
- Composing custom specialist roles and comparing runs stay CLI features for now.

## Success criteria

- The six-vendor council from the README can be set up and started from the UI in under a minute.
- A user can tell, before starting, which seats will fail for a missing key and what to set.
- No API response, page or log contains key material (tested).
- Existing API stays backward compatible; all existing tests pass.

## Screenshots

`docs/design/web-ui/`: `before.jpg` (previous UI), `run-detail.jpg`, `new-run-per-seat.jpg`, `provider-keys.jpg`,
`running-dark.jpg`, `narrow-new-run.jpg`. All taken against a local test server with a fake transport (no model calls).
