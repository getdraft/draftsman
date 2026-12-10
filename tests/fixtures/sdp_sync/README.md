# SDP sync fixtures (#195)

- `product_repo/`: a product repository as the sender sees it (`.draft/sdp.yaml`).
- `central_workspace/`: the central DRAFT workspace as the receiver sees it, with the
  `ProductRegistration` for `example-org/absence-service` and the component the SDP places.
  The registration is `active` and pins `repository.id` 424242 and `repository.ownerId` 1001,
  which `tests/sdp_sync_identity.py` puts in every token for that repository (#518). Tests that
  need an unpinned or differently pinned registration rewrite the pins in a copy.

Tests copy both to a temporary directory; nothing here is changed by a test run.
