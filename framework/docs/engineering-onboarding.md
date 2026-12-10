---
type: documentation
title: "Engineering Onboarding Guide"
description: "As an Engineering representative, you are accountable for the **engineering layer** of the architecture catalog."
tags:
  - draft
  - documentation
  - engineering_onboarding
timestamp: 2026-06-12T21:06:02-07:00
---
# Engineering Onboarding Guide

> **Audience:** Product Developers, Tech Leads, and Software Architects.
> This guide is a quick tutorial to help product teams onboard and document their first application architecture in a DRAFT workspace.

---

## 1. Overview of the Engineering Layer

As an Engineering representative, you are accountable for the **engineering layer** of the architecture catalog. You own the software and data structures that define your product's boundaries. 

The Engineering layer comprises three core object types inside `catalog/engineering/`:
1. **ProductComponent** (`product-components/`): Represents a distinct, first-party runtime behavior (e.g. a microservice, web app, backend process, or job) that you deploy on a substrate.
2. **DataComponent** (`data-components/`): Represents a first-party data asset, table, collection, or database schema.
3. **SoftwareDeploymentPattern** (`software-deployment-patterns/`): Declares the complete, intended product deployment architecture (representing how your ProductComponents, DataComponents, and third-party services are grouped and organized).

```text
catalog/engineering/
  product-components/            ← Microservices, APIs, Background Workers
  data-components/               ← Database schemas, Datasets, PII assets
  software-deployment-patterns/  ← Product deployment diagrams and layouts
```

For ongoing operating standards, ticketing, routing, and Pull Request reviews, refer directly to the central [Draft Operations Guide](operations-guide.md).

---

## 2. Your First Action: Connect Your AI Assistant

DRAFT is Git-native and repo-first. You do not need to install local CLI tools. You interact with DRAFT using the AI assistant connected to your repository workspace. 

Copy the prompt below and paste it into your AI assistant chat window to start a session:

```text
I need a draftsman. Open a drafting session to document my new product service.
```

Your AI assistant will immediately assume the **Draftsman** role, read your workspace configuration, and guide you through the process step-by-step.

---

## 3. Modeling Your Software

To document a service or application correctly, follow the three-tiered modeling sequence:

### Step 1: Create a ProductComponent
For every microservice or runtime process, author a `ProductComponent` YAML file in `catalog/engineering/product-components/`:
* Define a unique `uid` (your AI Draftsman will generate this).
* Set `repoUrl` pointing to your service repository.
* Specify `classification` (e.g., `service`, `web-application`, `background-worker`).
* Declare network boundaries (`networkBindings`) and configuration dependencies.
* Use `runtimeSpec.ports` for service-owned listener or egress port metadata, and `runtimeSpec.dependencies` for simple runtime dependencies the component consumes without asking Shared Services to edit the underlying RuntimeService.
* **Important:** Link the component to your team ID by setting the `owner.team` property (e.g., `owner.team: billing-team`).

### Step 2: Create a DataComponent (If your service owns data)
If your service owns a database table, queue, or dataset, author a `DataComponent` YAML file in `catalog/engineering/data-components/`:
* Specify the `targetEngine` (e.g. `postgres`, `dynamodb`).
* Declare data governance markers: set `dataClassification` (e.g., `internal`, `confidential`) and `containsPII` (`true`/`false`).
* Bind it to the host or service it runs on using the `runsOn` reference.

### Step 3: Define Your SoftwareDeploymentPattern (SDP)
The SDP is your product's "architectural blueprint." Product engineering teams own their SDPs directly in their application source repositories (`.draft/sdp.yaml`).

---

## 4. Decentralized Repository Setup & Pattern 2 Auto-Sync

DRAFT uses **Pattern 2 Least-Privilege Sync**: your product repository pushes its `.draft/sdp.yaml` payload to the central company catalog (`drafting-table`) via ephemeral tokens on PR merge. The central catalog has **ZERO read credentials to your private source code repository**!

```text
 ┌──────────────────────────────────────────────┐          ┌─────────────────────────────────────────────┐
 │  PRODUCT CODE REPO (e.g. github.com/acme/app)│          │  CENTRAL CATALOG REPO (drafting-table)      │
 └──────────────────────┬───────────────────────┘          └──────────────────────┬──────────────────────┘
                        │                                                         │
 1. Local IDE Assistant │                                                         │
    scans the repo and  │                                                         │
    proposes the SDP    │                                                         │
                        │                                                         │
 2. Pull request checks │                                                         │
    DRAFT preview and   │                                                         │
    DRAFT YAML drift    │                                                         │
                        │                                                         │
 3. Merge PR in app repo│                                                         │
    GitHub Action fires ├───────────────── Pattern 2 Token Push ──────────────────►│
    ephemeral token     │       (Payload: .draft/sdp.yaml + .draft/catalog/)      │ Syncs payload & validates
                        │                                                         │ catalog automatically
```

### 3-Step Local Developer Onboarding:
1. **Register Product**: In a clone of `drafting-table`, run `/draft register` and name every repository of the product. The assistant runs `discover_product.py`, which reads each repository's permanent GitHub ids and scans its files, proposes one pinned `product_registration` per repository (`status: pending`), asks only what it could not find out, and opens one pull request. A Draft Admin approves it and sets `status: active`.
2. **Describe the Product**: In each product repository, run `/draft guide`. The assistant scans your `Dockerfile`, `docker-compose.yml` or `main.tf` first and proposes `.draft/sdp.yaml` from it, then asks only what the code does not show. Copy the team CI workflow (`.draft/framework/templates/github/product-repo-draft-ci.yml.tmpl` in `drafting-table`) to `.github/workflows/draft.yml` yourself; no command writes it.
3. **Validate & Merge**: Pull requests get the **DRAFT preview** check (your YAML validated against `drafting-table`) and **DRAFT YAML drift**. To check locally, run `python3 <table>/.draft/framework/tools/team_ci.py preview --repo-root . --repository OWNER/NAME --table <table>`; a product repository has no `.draft/framework/` of its own. On merge, the workflow syncs `.draft/sdp.yaml` and `.draft/catalog/` to `drafting-table`.

See [decentralized-sdp-setup.md](decentralized-sdp-setup.md) for the sync, the team CI workflow and the registration policy, and [drafting-table-bootstrap.md](drafting-table-bootstrap.md) for setting up the drafting table itself.

---

## 5. Operational Best Practices

* **Active Ownership:** Every engineering file you create **must** have your team ID mapped under `owner.team` matching the approved workspace team registry. Missing team mappings will trigger validation failures on complete objects.
* **Incremental Drafting:** When starting a new design, set `catalogStatus: stub` or `catalogStatus: incomplete`. The validator will output warnings for incomplete evidence but will allow you to merge skeletal files so they are visible.
* **Resolve Gaps Programmatically:** In `drafting-table`, run `/draft validate` in your AI chat window to check your changes before opening a pull request (in a product repository, use the preview command above). The validator will analyze your schemas, cross-references, and platform dependencies, highlighting exact repair steps if warnings or errors are found.
* **Justify Exceptions Cleanly:** If your product deviates from standard platform rules (e.g. running a non-standard database), add clear architectural reasoning inside the object's `notes` field. The Draftsman will read these notes and use them to satisfy platform RequirementGroup compliance checks automatically during reviews.

For detailed guidelines on issue ticketing, lifecycle states, standard dispositions, and CODEOWNERS review routing, see the [Draft Operations Guide](operations-guide.md).
