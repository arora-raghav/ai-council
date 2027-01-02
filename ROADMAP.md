# Roadmap

AI Council's job is to give a decision a second, third and fourth opinion that you can check. It should cost less than a meeting and leave a clearer record than a chat log.

This roadmap is ordered by one question: **what most increases trust that the council's answer is better than asking one model?** It is a plan, not a promise. Open an issue or a Discussion to argue with it.

## Shipped

| Version | What landed |
|---|---|
| 0.2.0 | Blind rotated peer critique, Devil's Advocate, SHA-256 citation grounding, fail-closed `RunLedger`, zero-JS HTML reports |
| 0.2.1 | PyPI package `ai-council-cli`, `uvx` support, trusted publishing |
| 0.2.2 | Groq, DeepSeek, Mistral and Together routes; bash, zsh and fish completions |
| 0.3.0 | JSON and SARIF reports, presets, custom roles, Git diff review, history, bundles, batch runs, local web UI with saved API keys, custom gateways that can be mixed seat by seat, Amp sign-in seats, Git review secret-leak fix, `recover` command, `--model all=`, `findings --fail-on`, 429 retry, rejected vs unknown calls |

## Now: make every run safe to leave unattended (v0.4)

1. **Spend cap per run.** `--max-cost 0.50` with a cost estimate shown before the first call, and a clean stop when the cap is reached.
2. **Model fallback.** `--fallback critic=google/gemini-3.5-flash-lite` for refusals and 5xx errors. A fallback is allowed only for calls that are recorded as `rejected`, so nothing is paid for twice.
3. **Release automation** ([#21](https://github.com/arora-raghav/ai-council/issues/21)): tag → GitHub release → PyPI.
4. **Steadier CI on macOS:** pin the runner image so a missing GitHub machine stops showing up as a red check.

## Next: prove it and put it where reviews happen (v0.5)

5. **Public benchmark.** A set of code samples and decision briefs with known, planted issues, scored for council vs a single model vs majority vote, per model mix and reasoning level. Results published in the repo and re-run on each release. This is the claim the project most needs to back up.
6. **GitHub Action.** `uses: arora-raghav/ai-council@v1` reviews a pull request's diff, posts a summary comment, uploads SARIF to code scanning, and fails the check with `--fail-on`.
7. **MCP server.** `ai-council mcp` exposes `council_review`, `council_findings` and `council_follow_up`, so Claude Code, Cursor and other agents can ask for a council before a risky change.

## Later: deeper councils and more kinds of decisions (v0.6+)

8. **Suggested context.** The council proposes the extra files it wants to read, and you approve them before anything is sent.
9. **Outcome tracking.** Mark a past decision right or wrong months later, and see which roles and models were reliable.
10. **Domain councils.** Ready-made role sets for contracts, vendor selection, hiring plans, and investment or property decisions.
11. **More inputs.** PDFs and saved web pages, with page-level citations checked the same way file lines are checked now.
12. **Team decision log.** A shared runs root with approval from Slack or Teams, and an exportable audit trail.

## Out of scope

- Letting reviewers run code, edit files or browse. The read-only, text-only boundary is the product.
- A hosted SaaS. Runs and keys stay on your machine.
