---
description: Register a product, across all of its repositories, in the drafting table with one pull request
argument-hint: "[product name and repositories — leave empty to be asked]"
allowed-tools: [Read, Glob, Grep, Bash, Write, Edit, AskUserQuestion]
---

# /draft register

This verb is delivered by the `draftsman-author` skill (Onboarding a product). Run it in a clone of the drafting table.

1. Find the skills directory: `.draft/framework/skills/` if it exists (company workspace), otherwise `framework/skills/` (upstream repository). Do not use `.claude/skills/`; that is a generated copy.
2. Read `draftsman-core/SKILL.md` and `draftsman-core/references/onboarding.md` in that directory, then `draftsman-author/SKILL.md`.
3. Discover first: run `python3 .draft/framework/tools/discover_product.py --workspace .` with one `--repo` per repository the user names (a local clone or `OWNER/NAME`). It changes nothing and lists only the questions it could not answer.
4. Ask those questions, then rerun with the answers and `--write --open-pr`. Report the pull request and remind the user that a Draft Admin sets `status: active` on approval.
