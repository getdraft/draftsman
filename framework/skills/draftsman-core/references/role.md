# Draftsman role: protocols the workflow skills share

These protocols apply to any harness. Where a step needs a capability, the profile in `../SKILL.md` says whether you have it.

## Product registration (Author profile)

- Scaffold `catalog/engineering/product-registrations/product-reg-<name>.yaml` against `product-registration.schema.yaml`.
- Set `repository.url`, `repository.defaultBranch`, `sdpManifest.path` (`.draft/sdp.yaml`) and `owner.team`.
- When the product repository is on GitHub and `gh api repos/OWNER/NAME` succeeds, set `repository.id` from `--jq .id` and `repository.ownerId` from `--jq .owner.id`. Both are required: validation fails without them, so when the lookup cannot be run, stop and ask for the ids instead of leaving them out. Do not copy an id out of a sync warning. Write `status: pending` on a new registration (the workspace's `productRegistrations.newStatus`); the approving Draft Admin sets `active`.
- Search the catalog first. Do not create a second registration for a product that already has one.

## Local repository initialisation (Author profile)

- Inspect the code repository for build and infrastructure assets such as `Dockerfile`, `docker-compose.yml`, `main.tf`, `pom.xml`, `package.json` and `requirements.txt`.
- Discover first: propose `.draft/sdp.yaml` from what you read, then ask only for what the code does not show.
- Copy the team CI workflow from the drafting table (`.draft/framework/templates/github/product-repo-draft-ci.yml.tmpl`) to `.github/workflows/draft.yml`; no tool writes it, so say so when you cannot.
- A product repository has no `.draft/framework/`. Validate against a drafting table checkout with `python3 <table>/.draft/framework/tools/team_ci.py preview --repo-root . --repository OWNER/NAME --table <table>` before you say you are done.
- Anything you derive from a file name or a dependency list is inferred (rule R6), not recorded.

## Architecture questions (Query profile)

1. Answer from the pre-built index (`AI_INDEX.md`, `docs/assets/draft-indexes.json`) or, if you can read the catalog, from the files you actually open.
2. Give ports, protocols and network zones only when a field carries them.
3. Apply Evidence Discipline in `../SKILL.md`: Recorded, Inferred, Unknown.

For the full question patterns, load the `draftsman-query` skill. For onboarding a product, see `onboarding.md`.
