---
name: draftsman-bootstrap
description: Use when an adopting company sets up its drafting table for the first time, or repairs one, so product syncs flow automatically (GitHub Apps, secrets, rulesets, sync workflows). Needs the Author profile and a signed-in gh.
---

# Draftsman Bootstrap

Load `draftsman-core` first. This skill needs the **Author profile**: you run local commands with the person's own `gh` sign-in. It drives the tested tools; it never edits GitHub settings by hand and never handles a private key itself.

The tools live in `framework/tools/` of a framework checkout (the folder `install-draft-table.sh` clones), or in `.draft/framework/tools/` once a drafting table exists. Below, `TOOLS` is whichever of the two you have.

## 1. Discover before you ask

Ask only for the GitHub owner (organization or personal account) and the drafting table's repository name if you cannot find them; then run the read-only preflight:

```bash
python3 TOOLS/bootstrap_preflight.py --owner OWNER --table TABLE
```

It changes nothing. Read every finding back in plain words, grouped by its level:

- **OK**: nothing to do.
- **WARN** or **CHECK**: say what it means and whether to continue. A personal-account owner, for example, means the Apps leave with that person.
- **OWNER**: an organization owner must do this one step, or change a setting. Say exactly which one, then stop until it is done.
- **BLOCKED**: stop. Say what is missing (a tool, a scope, a permission) and how to get it.

Then propose the values the preflight could not settle. Defaults come from the tool's own options: the validation workflow name, the required check, approvals, secret scope and visibility, and any product repositories. Ask only about the ones the person may want to change.

## 2. Run the bootstrap

```bash
python3 TOOLS/bootstrap_table.py --owner OWNER --table TABLE [options you agreed]
```

Before each GitHub screen the tool prints what the screen is for and what to click. Repeat that in your own words and wait for the person:

- **Create App** (twice: the dispatch App and the receiver App). Say what the App can do: the dispatch App gets Contents read and write; the receiver App gets Contents and Pull requests read and write. Neither gets organization permissions, administration or events.
- **Install App**: choose **Only select repositories** and pick the drafting table alone. If GitHub shows **Request** instead of **Install**, an organization owner must approve it.

Never ask the person to paste a private key or a token into the chat. The tool stores keys straight into Actions secrets.

## 3. Report and rerun

The tool ends with a self-check. Report each step (preflight, repository, workspace, apps, settings, rulesets, self-check) as done, skipped or waiting, and what to do about any that wait.

Rerunning is safe: every step detects what already exists and changes only what differs, and the tool never creates a second App. Use `--check` to report without changing anything. To recover a lost App secret, generate a new key in the App's settings, save it to a file, and pass `--receiver-key-file` or `--dispatch-key-file`.

## 4. Hand over

When the self-check passes, the drafting table has its validation, receiver and merge workflows, both Apps, `DRAFT_SYNC_AUTO_MERGE=true` and rulesets A, B and C. Point teams at the registration flow in `draftsman-core` (`references/onboarding.md`) and the team CI workflow in `.draft/framework/docs/decentralized-sdp-setup.md`. The permission minimums are in `.draft/framework/docs/drafting-table-bootstrap.md`.
