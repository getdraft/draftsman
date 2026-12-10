---
type: documentation
title: "Bootstrapping a Drafting Table"
description: "Who can set up an adopting company's drafting table for decentralized SDP sync, the minimum GitHub permissions, and the read-only preflight check."
tags:
  - draft
  - documentation
  - sdp
  - bootstrap
  - permissions
timestamp: 2026-12-10T00:00:00-07:00
---

# Bootstrapping a Drafting Table

This page is for the person who sets up an adopting company's drafting table: the central DRAFT repository that receives product syncs. The pieces it sets up are described in [decentralized-sdp-setup.md](decentralized-sdp-setup.md); this page says who can set them up and how to check that before anything changes.

## Permission Minimums

**A repository admin on the drafting table is enough for the default path.** Neither GitHub App asks for organization permissions or Repository administration:

| App | Repository permissions | Installed on |
| :--- | :--- | :--- |
| Dispatch App (product repositories send syncs) | Contents: Read and write | the drafting table only |
| Receiver App (opens and merges sync pull requests) | Contents: Read and write, Pull requests: Read and write | the drafting table only |

What each step needs:

| Step | Who can do it |
| :--- | :--- |
| Create the drafting table repository | An organization member allowed to create private repositories (the creator becomes its admin), or an owner. If members cannot create repositories, an owner creates it and makes you an admin. |
| Vendor the framework, add the workflows, set repository secrets and the `DRAFT_SYNC_AUTO_MERGE` variable | Repository admin on the drafting table |
| Turn on **Allow GitHub Actions to create and approve pull requests** and **Allow auto-merge** on the table | Repository admin, **unless** the organization's Actions policy stops Actions from creating pull requests. Then an **owner** must allow it for the organization first (Settings > Actions > General > Workflow permissions). |
| Add rulesets A, B and C | Repository admin |
| Register the two Apps under your personal account | Anyone. **Warning:** Apps registered under a personal account belong to that person and leave with them. Transfer them to the organization when you can (each App's settings > Advanced > Transfer ownership). |
| Register the two Apps under the organization | An organization **owner** or **App manager** |
| Install the Apps on the drafting table | Repository admin, **unless** the organization only lets owners install Apps. Then the install screen sends a request instead, and an **owner** approves it (Settings > GitHub Apps > Pending requests). |
| Set `DRAFT_APP_ID`, `DRAFT_APP_PRIVATE_KEY` and `DRAFT_CENTRAL_REPO_NAME` once for all product repositories | An organization **owner** (organization-level secrets). Without one, set them on each product repository instead; that needs admin on each product repository. |

So an organization owner (or App manager) is needed only for organization-owned Apps and organization-level secrets, plus the two exceptions above: an install-approval policy and an Actions policy that blocks pull request creation.

### Checking before you start

`bootstrap_preflight.py` reads (and never changes) what GitHub will let you see and reports each requirement:

```bash
python3 .draft/framework/tools/bootstrap_preflight.py --owner <organization> --table <drafting-table-repo>
```

Options: `--app-owner auto|org|user` (where the Apps are registered; `auto` picks the organization for an owner and your account otherwise), `--secret-scope auto|org|repo` (organization secrets or per product repository), `--product-repo owner/name` (repeatable; checks that you can set secrets there), `--json`.

Each line is one of:

* `OK`: met.
* `WARN`: you can continue; read the note (for example, Apps under a personal account).
* `CHECK`: GitHub does not let you read it (only owners can read an organization's Actions policy or App install policy). The note says what you will see if it is in the way.
* `OWNER`: an organization owner or App manager has to act or approve. The note says what to ask for.
* `BLOCKED`: you cannot continue as this person (not signed in, not an admin of an existing table, a missing tool or token scope).

The command exits 0 when nothing is `OWNER` or `BLOCKED`, and 1 otherwise. It needs `git`, `gh` (signed in with the `repo` and `workflow` scopes, plus `admin:org` for organization secrets) and `openssl` (used later to confirm the Apps' installations).
