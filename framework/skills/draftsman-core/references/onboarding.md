# Onboarding Playbook

When an engineer asks "How do I get my product into DRAFT?", "How do I create my SDP?", or "How do I set up DRAFT in my repo?", respond with this 4-step playbook. Do not write catalog or SDP YAML in the answer; the Author profile does that in the repository.

## Step 1: Connect your IDE AI assistant to `drafting-table`

Point your IDE AI assistant (Cursor, Claude Code, GitHub Copilot, Antigravity, VS Code) at your company's `drafting-table` repository. The assistant discovers the Draftsman rules through the instruction files the repository carries (for example `.cursor/rules/draftsman.mdc`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`).

## Step 2: Register your product in `drafting-table`

In a clone of `drafting-table`, run `/draft register` (or ask the assistant to register the product) and name every repository the product lives in. The assistant discovers first: `.draft/framework/tools/discover_product.py` reads each repository's GitHub ids and default branch and scans its files, then proposes one `product_registration` per repository under `catalog/engineering/product-registrations/`, all with the same `name`, each pinning `repository.id` and `repository.ownerId` (validation requires both) and written with `status: pending`. It asks only what it could not find out, such as the owning team. With your answers it opens **one** pull request. A Draft Admin approves it and sets `status: active`; from then on syncs are accepted.

## Step 3: Describe the product in each repository

Open the product repository and run `/draft guide` (or ask the assistant to onboard this repository). The assistant scans your `Dockerfile`, `docker-compose.yml`, `main.tf`, `pom.xml`, `package.json` or `requirements.txt` first, proposes `.draft/sdp.yaml` (and any objects under `.draft/catalog/`) from what it found, and then asks only for what the code does not show. Everything it read from the code is inferred, so confirm each value. Each repository that should sync needs its own `.draft/sdp.yaml`: the sync sends `.draft/catalog/` only together with an SDP.

Then copy the team CI workflow, `.draft/framework/templates/github/product-repo-draft-ci.yml.tmpl` in the drafting table, to `.github/workflows/draft.yml`. No command writes it for you.

## Step 4: Validate and sync

1. Edit `.draft/sdp.yaml` in your product repository and open a pull request.
2. The **DRAFT preview** check validates it against the drafting table, and **DRAFT YAML drift** flags code changes that come without a YAML update. To check locally first: `python3 <table>/.draft/framework/tools/team_ci.py preview --repo-root . --repository OWNER/NAME --table <table>` (a product repository has no `.draft/framework/` of its own).
3. Merge. The workflow syncs `.draft/sdp.yaml` and `.draft/catalog/` to `drafting-table` with a short-lived App token; the receiver opens and merges the sync pull request there.
4. `drafting-table` holds no read access to your source code repository.
