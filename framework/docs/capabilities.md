---
type: documentation
title: "Capabilities"
description: "A Capability is a first-class framework object that names an architecture"
tags:
  - draft
  - documentation
  - capabilities
timestamp: 2026-06-12T21:06:02-07:00
---
# Capabilities

## What A Capability Is

A Capability is a first-class framework object that names an architecture
outcome the Draftsman can reason about. Requirements can point to a capability,
and the Draftsman can then look up the company-approved TechnologyComponents
that implement it.

Capabilities use generated `uid` values like other first-class objects. Humans
should resolve them by name, alias, domain, or file path. A capability declares
its strategy domain with the required `domain` field; Domain objects do not
author a duplicate `capabilities` list. Browser, AI, and search read models
derive domain→capability indexes from `capability.domain` during generation.

## Where Capabilities Live

Framework base capabilities live in:

```text
framework/configurations/capabilities/
```

Company workspaces add implementation mappings in:

```text
configurations/capabilities/
configurations/object-patches/
```

Framework base capability files intentionally ship with empty
`implementations` and a `definitionOwner`, not a company `owner`. The
definition owner maintains the capability vocabulary. The company owner is the
team accountable for deciding which vendor products may satisfy the capability.

When a workspace assigns any implementation lifecycle entries, the effective
capability must include `owner.team`. That owner is the decision authority for
moving TechnologyComponents through `candidate`, `preferred`, `existing-only`,
`deprecated`, and `retired`.

## Requirement Traceability

DRAFT is requirement-first. Requirements create demand for capabilities, and
capabilities provide the reusable vocabulary for satisfying that demand.

A Capability may be created as `stub` or `incomplete` while a RequirementGroup is
still being shaped. A Capability must not be marked `complete` until at least
one RequirementGroup requirement references it through `relatedCapability` or
a satisfaction mechanism criteria capability. The validator warns on incomplete
orphan capabilities and fails complete orphan capabilities.

This preserves a many-to-many model: one requirement can point to a capability,
and one capability can satisfy requirements in multiple groups. A capability
does not belong to exactly one RequirementGroup.

## Native vs Company-Local Capabilities

DRAFT ships a native capability vocabulary for architecture outcomes that are
generic to software, data, network, security, observability, testing, delivery,
integration, and analytics — for example Application Runtime, Caching, Messaging,
Data Persistence, Object Storage, File Storage, API Gateway, DNS, CDN, WAF,
Traffic Management, CI/CD Pipeline, Artifact Management, Configuration
Management, Email Delivery, File Transfer, Data Integration, Analytics,
Reporting, Certificate Management, and the identity, secrets, and monitoring
capabilities. These are not company-specific vocabulary, so the framework owns
them and traces them from base RequirementGroups.

Use a native capability whenever your outcome matches one. Create a
company-local capability only for a genuinely company-specific architecture
outcome that the native set does not cover. Reaching for a local capability to
model a generic outcome (caching, messaging, an API gateway, object storage,
and so on) fragments vocabulary and UIDs across workspaces and forces the
workspace to invent local RequirementGroups just to satisfy traceability —
which makes the workspace look more custom than it is.

### Native Service Capabilities Are Self-Declared

A shared service declares the native capabilities it provides in its
`capabilities` list, and the **Service Capability RequirementGroup**
(`requirement-group-service-capability.yaml`) conditionally demands that the
service document how each declared capability is delivered:

- a `RuntimeService` declares outcomes such as Application Runtime, Service
  Mesh, Caching, or Messaging;
- a `DataStoreService` declares Data Persistence, Object Storage, or File
  Storage;
- a `NetworkService` declares API Gateway, DNS, CDN, or WAF (network function
  capabilities — Network Connectivity, Segmentation, Traffic Management, and WAN
  Connectivity — are traced from the NetworkService RequirementGroup).

Each requirement is conditional on the service self-declaring the capability, so
a service is never asked about a capability it does not provide. When a service
does declare a capability, it satisfies the requirement by resolving it to a
concrete implementation — a TechnologyComponent configuration or internal
component that provides the capability, or a relationship to a modeled service
that delivers it — or by committing a DecisionRecord that records the
architecture decision (including a documented decision that the capability is
not required). The DecisionRecord is referenced from the service's
`decisionRecords` list with a `capability` key naming the capability it
addresses.

An inline `note` is a *drafting placeholder*, not a satisfaction. It
lets a DraftingSession continue when the information or the right decision-maker
is not yet available, but it does not resolve the requirement. The requirement
is only met once that note is committed as a DecisionRecord (or the capability is
resolved to a concrete implementation).

Companies still own the **implementation lifecycle** decisions — which approved
TechnologyComponents may satisfy a native capability — through capability
overlays and object patches. The framework owns the capability *definition*; the
company owns *which products satisfy it*.

## Capability Lookup Procedure

When a requirement names `relatedCapability`, the Draftsman must use this lookup
procedure:

1. Resolve the RequirementGroup requirement.
2. Read `relatedCapability`.
3. Resolve the capability object from the effective model, checking workspace
   overlays before framework base.
4. Read `owner` to identify the company decision authority.
5. Read `implementations`.
6. Prefer implementations with `lifecycleStatus: preferred`, then `existing-only`.
7. Present the referenced TechnologyComponent or named configuration as a
   concrete interview choice.
8. If no implementation exists, ask which TechnologyComponent should satisfy
   the capability and flag that the capability owner must approve the lifecycle
   entry.

This keeps interviews grounded in the company's current acceptable-use
technology decisions.

When approved implementations exist, the Draftsman should ask a multiple-choice
question instead of an open-ended one. Candidate, deprecated, and retired
implementations are not default choices. "Something else" can be offered only as
an exception path that requires capability-owner review before it is accepted as
standard.

## Implementation Entries

Each implementation entry contains:

- `ref`: TechnologyComponent UID
- `lifecycleStatus`: company disposition for using that TechnologyComponent
- optional `configuration`: named TechnologyComponent configuration
- optional `notes`

The framework keeps vendor support facts on TechnologyComponents in
`vendorLifecycle`. Company adoption lives here, on the capability mapping.
Implementation entries must reference TechnologyComponents, not deployable
service objects or running systems, because lifecycle disposition is a decision
about a discrete vendor product and version. If a SaaS platform or managed
service is governed by the lifecycle program, model the vendor product as a
TechnologyComponent and compose the service-facing architecture separately as
a deployable object.

## Technology Standards View

The generated browser's **Technology Standards** page (left nav, or
`index.html#view=technology-standards`) shows one tile per Domain object in the
catalog, including domains that have no capabilities or no mapped
TechnologyComponents yet, so the page matches the content model. Capabilities
with no domain collect on one Unassigned tile. Opening a domain shows its
description, a lifecycle summary, and the TechnologyComponents grouped by
capability; opening a capability shows the capability owner, contact, lifecycle
status, TechnologyComponent, vendor/product/version, configuration, and notes.
This is the human-readable technology lifecycle table for a company workspace.
It replaces the earlier Acceptable Use and Technology Lifecycle views; their old
links (`#view=acceptable-use`, `#view=technologies`) still open the matching
Technology Standards page.

Adding a Domain YAML (or an `object_patch` that targets one) and regenerating is
enough for a new tile to appear; the browser has no list of domain names.

### Domain Tile Icons

A Domain may set an optional `icon`:

```yaml
icon: compute                          # a framework pictogram key
# or
icon: assets/domain-icons/payments.svg # an image in the workspace
```

The first match wins:

1. An image path (`.svg`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`) relative to
   the workspace root or to the Domain's own folder. The generator copies it to
   `docs/assets/domain-icons/` and the tile links it with a relative path. Paths
   outside the workspace are ignored.
2. A key from the framework pictogram set in `framework/browser/domain-icons/`:
   `analytics`, `compute`, `data`, `identity`, `integration`, `network`,
   `observability`, `security`, `delivery`, `ai`, `testing`, `generic`.
3. With no `icon`, a pictogram whose key matches the Domain's name or file name
   (or a word in either), as a convenience for the built-in domains.
4. Otherwise a monogram: the name's initials on a colour derived from the uid,
   stable across rebuilds.

To give a framework-provided Domain an icon without forking it, add an
`object_patch` with `patch: {icon: ...}`. An unknown key or a missing file only
prints a generator warning and falls back to the next rule.

If a user wants a TechnologyComponent added, retired, or moved between
`candidate`, `preferred`, `existing-only`, `deprecated`, and `retired`, the capability
owner listed in that view is the contact for the change request.
