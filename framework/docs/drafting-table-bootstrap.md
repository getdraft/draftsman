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

The command exits 0 when nothing is `OWNER` or `BLOCKED`, and 1 otherwise. It needs `git` and `gh` (signed in with the `repo` and `workflow` scopes, plus `admin:org` for organization secrets).

## Running the Bootstrap

An AI assistant can run this for you with the `draftsman-bootstrap` skill: it runs the preflight first, explains each finding and each GitHub screen, and asks only for what it cannot find out. To run it yourself, from a DRAFT framework checkout (for example the one `install-draft-table.sh` makes):

```bash
python3 framework/tools/bootstrap_table.py --owner <organization> --table <drafting-table-repo> --workdir <folder>
```

It runs these steps in order and stops at the first one that cannot finish, saying why:

1. **preflight**: the permission minimums above. `OWNER` or `BLOCKED` stops before anything changes.
2. **repository**: creates the drafting table (private) if it does not exist.
3. **workspace**: clones the table into `<folder>/<table>`, vendors `.draft/framework`, lays out `catalog/` and `configurations/` (an existing file is never overwritten), and writes the validation, receiver and merge workflows with [`sync_templates.py`](decentralized-sdp-setup.md#validation-workflow-name). It records non-secret choices in `.draft/bootstrap.yaml`. Changes are pushed to the default branch only while none of the DRAFT rulesets exist yet; after that they go to a `draft-bootstrap/<commit>` pull request for review, one at a time.
4. **apps**: creates the dispatch and receiver Apps and installs them. For each App the bootstrap first explains the GitHub screen in plain words and asks before opening it:
   * **Create.** A local page on `127.0.0.1` sends GitHub the App's manifest (name, the permissions in the table above, no webhooks, no events, private). You review it and click **Create GitHub App**; GitHub sends you back with a one-time code, and the bootstrap exchanges it for the App's id and private key. The key goes straight into Actions secrets through `gh secret set` on standard input and is then dropped: it is never written to disk or printed. The receiver App's id and key become `DRAFT_RECEIVER_APP_ID` and `DRAFT_RECEIVER_APP_PRIVATE_KEY` on the table. The dispatch App's become `DRAFT_APP_ID`, `DRAFT_APP_PRIVATE_KEY` and `DRAFT_CENTRAL_REPO_NAME`, as organization secrets when you are an owner (`--secret-visibility`, default `private`) and otherwise on each `--product-repo`.
   * **Install.** GitHub's install page opens. Choose **Only select repositories** and pick the drafting table only. If the button says **Request**, an owner approves it and you run the bootstrap again.
   * **Verify.** Signed as the App (a short-lived token made from the key still in memory), the bootstrap checks that the installation covers exactly the drafting table and no other permission.
   Each App's id and slug go into the repository variable `DRAFT_BOOTSTRAP_APPS` as soon as the App exists, so a rerun never creates a second one. If a secret goes missing later, generate a new private key in the App's settings and rerun with `--dispatch-key-file` or `--receiver-key-file`; the same option, with `--product-repo`, sets the dispatch secrets on a newly registered product repository. App names default to `<owner> DRAFT Dispatch` and `<owner> DRAFT Receiver` (`--dispatch-app-name`, `--receiver-app-name`; GitHub allows 34 characters).
5. **settings**: turns on **Allow auto-merge** and **Allow GitHub Actions to create and approve pull requests**, and sets the repository variable `DRAFT_SYNC_AUTO_MERGE=true`. If the organization's Actions policy refuses, it stops with what to ask an owner for.
6. **rulesets**: creates or updates rulesets A, B and C as defined in [Fully Automatic Merge](decentralized-sdp-setup.md#fully-automatic-merge), by name: `DRAFT A: required validation`, `DRAFT B: reviewed pull requests` and `DRAFT C: sync branches`. B and C name the receiver App as their bypass actor, so they are created once it exists. A ruleset that already enforces at least what is wanted is left alone; one that differs is replaced.
7. **self-check**: reads everything back and reports anything still missing. Run it on its own at any time with `--check`, which changes nothing.

**Safe to rerun.** Every step compares what is there with what is wanted and changes only the difference; a second run on a finished table makes no change. Options you leave out on a rerun keep the values recorded in `.draft/bootstrap.yaml`.

Options: `--install-wait <seconds>` (how long to wait for an installation, default 120), `--callback-port <port>` (local port for GitHub's redirect, default any free port), `--validate-workflow <name>` (the validation workflow's `name:`, default `Validate Catalog`), `--required-check <name>` (the check ruleset A requires, default `validate`, the validation workflow's job id), `--approvals <n>` (ruleset B, default 1), `--app-owner`, `--secret-scope`, `--secret-visibility` and `--product-repo` as for the preflight, `--check`.
