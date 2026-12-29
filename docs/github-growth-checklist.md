# GitHub Launch, Search & Growth Checklist

Use this checklist after pushing `feat/open-source-overhaul` and merging to `main` on `arora-raghav/ai-council`.

---

## 1. Optional Pre-Launch Git History Hygiene Check

Before announcing the repository publicly, review commit `eec9766` ("Initial commit"):

- Commit `eec9766` currently carries a placeholder author name and corporate author email (`<name>@<corporate-domain>`). Inspect it locally with `git show -s --format='%h %an <%ae>' eec9766`.
- If you want to replace that corporate email and placeholder name with your personal public GitHub identity before promoting the repo:
  1. Use `git filter-repo` (recommended) or an interactive rebase from root (`git rebase -i --root` + `git commit --amend --reset-author`) on a backup branch first.
  2. Verify every commit author/committer email with `git log --format="%h %an <%ae> | %cn <%ce>"`.
  3. Force-push `main` (`git push --force-with-lease origin main`) **before** tagging `v0.2.0` or sharing external links.

*(Skip this step if you prefer to preserve the original commit hash.)*

---

## 2. Repository Description & Homepage

Apply the exact search-optimized description (and optional website/docs URL):

- **Description:**
  `Multi-model AI engineering council with blind peer critique, Devil's Advocate review, and SHA-256 line-level citation grounding. Built with LangGraph.`

```bash
gh repo edit arora-raghav/ai-council \
  --description "Multi-model AI engineering council with blind peer critique, Devil's Advocate review, and SHA-256 line-level citation grounding. Built with LangGraph." \
  --homepage "https://github.com/arora-raghav/ai-council#readme"
```

---

## 3. GitHub Topics (11 High-Signal Tags)

Apply all 11 topics for GitHub Search and Explore ranking:

- `ai-agents`
- `multi-agent`
- `langgraph`
- `code-review`
- `architecture-review`
- `llm-council`
- `llm-evaluation`
- `python`
- `cli`
- `developer-tools`
- `static-analysis`

```bash
gh repo edit arora-raghav/ai-council \
  --add-topic ai-agents \
  --add-topic multi-agent \
  --add-topic langgraph \
  --add-topic code-review \
  --add-topic architecture-review \
  --add-topic llm-council \
  --add-topic llm-evaluation \
  --add-topic python \
  --add-topic cli \
  --add-topic developer-tools \
  --add-topic static-analysis
```

Or set the exact topic list atomically via the GitHub REST API:

```bash
gh api \
  --method PUT \
  -H "Accept: application/vnd.github+json" \
  /repos/arora-raghav/ai-council/topics \
  -f 'names[]=ai-agents' \
  -f 'names[]=multi-agent' \
  -f 'names[]=langgraph' \
  -f 'names[]=code-review' \
  -f 'names[]=architecture-review' \
  -f 'names[]=llm-council' \
  -f 'names[]=llm-evaluation' \
  -f 'names[]=python' \
  -f 'names[]=cli' \
  -f 'names[]=developer-tools' \
  -f 'names[]=static-analysis'
```

---

## 4. Social Preview Image (1280x640)

GitHub does not expose a REST/CLI API for uploading social preview banners, so upload it once in the repository settings UI:

1. Open **https://github.com/arora-raghav/ai-council/settings**.
2. Under **General -> Social preview**, click **Edit -> Upload an image...**.
3. Upload `docs/assets/social-preview.png` (`1280x640`).
4. Verify link unfurls via GitHub/OpenGraph preview after saving.

---

## 5. Tag & Publish `v0.2.0` Release

Once `main` is green in GitHub Actions across `ubuntu-latest` and `windows-latest`, and the tests pass on macOS (locally, or with **Run workflow** on the CI workflow):

```bash
git checkout main
git pull --ff-only origin main
git tag -a v0.2.0 -m "Release v0.2.0: cross-platform package, pluggable API transport, and multi-OS CI"
git push origin v0.2.0

gh release create v0.2.0 \
  --repo arora-raghav/ai-council \
  --title "v0.2.0 — Cross-Platform Package & Pluggable API Transport" \
  --notes-file CHANGELOG.md
```

*(Tip: Trim the `--notes` body to the `[0.2.0]` section of `CHANGELOG.md` in the GitHub Release editor if you prefer single-release notes.)*

---

## 6. Post-Release Trust & Community Signals

- [ ] Confirm the **CI** badge in `README.md` renders green on `main`.
- [ ] Enable **Private vulnerability reporting** under **Settings -> Code security and analysis** so `SECURITY.md` advisory links work immediately.
- [ ] Create 2–3 starter `good first issue` / `help wanted` issues (for example: additional OpenAI-compatible provider presets, JSON/SARIF export, or shell completions).
