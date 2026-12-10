# Proposal: One Registration per Repository, or One Multi-Repository Registration

**Status**: Proposal. **Needs the framework maintainer's decision.** Nothing in this document changes a schema, a tool or a workflow by itself. The build for #518 proceeds on the recommended default below and can switch before release if the decision goes the other way.
**Context**: #518 (team registration through discovery). The forward sync path is described in [decentralized-sdp-setup.md](../decentralized-sdp-setup.md).

---

## 1. Question

An adopting company's product often lives in more than one repository: an API, a worker, a web front end, an infrastructure repository. The Draftsman skill will discover the architecture across all of them and open **one** pull request on the drafting table that registers the product. The admin's approval of that pull request (ruleset B) is the only gate; after it, syncs flow automatically.

What does that pull request add?

* **Option A**: one `product_registration` per repository, all in the same pull request.
* **Option B**: one `product_registration` that lists every repository of the product.

## 2. What the sync engine assumes today

These are properties of the built and tested engine (`sdp_sync.py receive`, `publish` and `merge`), not preferences:

1. **Identity is per repository.** A sync is authenticated by the sending repository's Actions OIDC token. `repository`, `repository_id` and `repository_owner_id` identify exactly one repository.
2. **Exactly one registration may name a repository.** `receive` finds the registration by repository URL and refuses ambiguity.
3. **The cache, the branch and the pull request are per repository.** Accepted files go to `.draft/external_sdps/<owner>__<name>/`, are published on `draft-sync/<owner>__<name>` and merged by a merge check that refuses anything outside that one folder.
4. **Ownership is per sync.** Every object in a sync must have a UID no other product or the central catalog owns, and a product "only speaks for its own objects".
5. **References may cross products.** A UID an object mentions must be in the same sync or already resolve in the central workspace, which includes other products' caches.

## 3. Options

### Option A: one registration per repository

The pull request adds one file per repository. The repository that holds the product's Software Deployment Pattern (`.draft/sdp.yaml`) is the **primary** and its file is `product-reg-<product>.yaml`. Each other repository gets `product-reg-<product>-<repository>.yaml` and syncs only its own objects. A repository that syncs needs its own `.draft/sdp.yaml`: `pack` sends `.draft/catalog/` only together with an SDP, and a repository without one sends a delete, which caches nothing for it. The files share `name`, `owner` and `businessContext`.

* **Engine change:** none. Every property in section 2 holds as it is.
* **Security:** unchanged. A compromised or mistaken repository can only replace its own cache folder; it cannot speak for a sibling.
* **Review:** one pull request and one approval, as the spec requires. The reviewer sees one file per repository, each pinned (`repository.id`, `ownerId`), which is the thing they are approving.
* **Lifecycle:** a repository can be added, suspended or retired on its own by editing its file.
* **Cost:** N files for an N-repository product; the product is the set of files with the same `name`. The browser can group them by that name (a later change).

### Option B: one multi-repository registration

The pull request adds one file with a list, for example `repositories: [{url, id, ownerId, defaultBranch, role: primary}, ...]`.

* **Engine change:** `receive` must match the token against any entry and know which entry sent the sync; rule 2 becomes "exactly one entry in one registration"; the cache, branch and merge confinement must stay per repository (otherwise one repository could replace a sibling's objects), so section 2's items 3 and 4 still need a per-entry key; the result path, the reports and the receiver's failure messages all gain an entry. That is a change to the identity-checking path of the receiver, which is the most security-sensitive code in the framework.
* **Schema:** a new list field and the rules that keep `repository` and `repositories` from both being set. A minor version and a migration.
* **Review:** one file, which reads well for a person. Adding a repository later is an edit to a shared file, so a change to one repository's entry is a change to the whole product's registration.

### What neither option solves

A product's SDP in the primary repository may reference a component that a sibling repository owns. Under either option the two repositories push separately, so if the primary syncs first, its reference check fails with the missing UID named until the sibling has synced once. The team CI workflow (#519) reports that failure in the product run; rerunning the primary's sync after the sibling's first sync clears it. A single atomic multi-repository sync is not in scope for either option.

## 4. Recommendation (the default the build uses)

**Option A, one registration per repository, all opened in one pull request.**

It meets every requirement in #518 (one pull request, one approval gate, pinned ids, automatic syncs afterwards), needs no change to the receiver's identity, cache or merge confinement, and keeps the blast radius of every repository to its own folder. Option B's only advantage, a single file, is a presentation concern the browser can address by grouping registrations that share a `name`.

The build therefore:

* has the skill write one registration file per discovered repository, primary first, in one pull request;
* keeps `repository` a single mapping in `product-registration.schema.yaml`;
* adds `status` (`pending`, `active`, `suspended`) per registration, so one repository of a product can be suspended without touching the others;
* makes an unpinned GitHub registration a validation error per file.

## 5. Decision needed

1. **Registration model:** Option A (recommended) or Option B.
2. If Option A: should registrations of one product share an explicit grouping field (for example `businessContext.productFamily`, or a new `product` key), or is a shared `name` enough? The build uses a shared `name` and adds no field.
3. **Status default for files without `status`:** the build treats a missing `status` as `active`, so existing registrations keep syncing, and has the skill always write `status: pending` for new ones (an admin flips it to `active` in the same approval or right after).
