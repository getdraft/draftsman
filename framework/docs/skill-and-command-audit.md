---
type: documentation
title: "Skill and Slash-Command Audit"
description: "Which /draft verbs and Draftsman skills are kept, changed, added or removed, and the documentation claims that promised more than the code did (#521)."
tags:
  - draft
  - documentation
  - skills
  - onboarding
timestamp: 2026-12-10T00:00:00-07:00
---

# Skill and Slash-Command Audit (#521)

The Draftsman works **discovery first, interview second**: it proposes from what the repositories, GitHub and the catalog already show, marks each proposal inferred, and asks only for what it could not find out. This audit checks every `/draft` verb and skill against that direction and against the code that exists.

## Verbs and skills

| Entry point | Delivered by | Decision | Notes |
| --- | --- | --- | --- |
| `/draft guide` | `draftsman-author` | Keep, changed | The workflow now scans and searches before it interviews (steps 3 and 4), and gains an Onboarding a product section. |
| `/draft register` | `draftsman-author` with `discover_product.py` | Added | Replaces the undocumented `@Draftsman register my product` phrase: discovery across every repository, one pinned registration each, one pull request. |
| `/draft review` | `draftsman-review` | Keep | Reviews pull requests and audits content; no promise beyond the skill. |
| `/draft update` | `draftsman-update` | Keep | Framework upgrades for Draft Admins. |
| `/draft migrate` | `migrate.md` (direct) | Keep | Runs `migrate_relationships.py`. |
| `/draft validate` | `validate.md` (direct) | Keep, scoped | Valid in the drafting table only; a product repository has no `.draft/framework/`, so the docs now send product teams to `team_ci.py preview`. |
| `/draft init` | nothing | Removed from the docs | It was documented in the README, `engineering-onboarding.md` §4 and the onboarding reference, but no verb, action file or tool existed. Its steps are now `/draft register` (drafting table) and `/draft guide` (product repository). |
| `draftsman-bootstrap` | `bootstrap_preflight.py`, `bootstrap_table.py` | Added (#516) | Drafting table setup: preflight first, then the bootstrap with each consent screen explained. |
| `draftsman-core`, `-query`, `-maturity`, `-diagram` | | Keep | No change in direction. |

## Claims that promised more than the code

| Where | Claim | Fact | Fix |
| --- | --- | --- | --- |
| `engineering-onboarding.md` §4, `references/onboarding.md` step 3, `README.md` | `/draft init` scaffolds `.draft/sdp.yaml` and `.github/workflows/draft-sync.yml` | No `/draft init` verb; nothing writes a workflow file | The assistant proposes the SDP from a scan; the team copies `product-repo-draft-ci.yml.tmpl` itself, and the docs say no command writes it |
| Same places, `references/role.md`, `draftsman.md` | Validate locally with `.draft/framework/tools/validate.py` in the product repository | Product repositories have no vendored framework | `team_ci.py preview` against a drafting table checkout, and the **DRAFT preview** check |
| `engineering-onboarding.md` §4 diagram | The sync payload is `.draft/sdp.yaml` | `pack` sends `.draft/sdp.yaml` and `.draft/catalog/` | Diagram updated |
| `references/role.md` | Leave the GitHub ids unset when they cannot be looked up | Validation now fails without them (#518) | Stop and ask for the ids |
| `decentralized-sdp-setup.md` §1 | Copy the receiver and merge templates by hand | `draft-table onboard` and the bootstrap install them (#516) | Section 1 says so, with `sync_templates.py` for existing workspaces |
| `product-registration-model.md` | A non-primary repository syncs only `.draft/catalog/` | `pack` sends `.draft/catalog/` only with an SDP | Each syncing repository needs its own `.draft/sdp.yaml` |
| `setup-mode.md` | Discovery Mode "automatically" scans and imports | The Draftsman reads exports the person provides and proposes | Reworded: nothing is imported without review |

## Not changed here

* `setup_ide.py` has no `--help`: any invocation, including `--help`, writes the IDE projections. It works as documented; a dry-run flag would be a separate change.
* The return path (`proposals/sdp-return-path.md`) stays design only.
