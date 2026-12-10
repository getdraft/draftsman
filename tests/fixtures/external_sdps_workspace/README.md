# External SDP cache fixture (#520)

A central workspace whose only product content is a synced snapshot under
`.draft/external_sdps/example-org__absence-service/`: the product's SDP and its
product component. The central `catalog/` holds only the runtime the SDP runs on.

`tests/test_external_sdps_loading.py` checks that every tool that reads the
workspace (`validate.py`, `generate_browser.py`, `generate_indexes.py`,
`generate_c4.py`, `generate_backstage.py` and `repair_uids.py`) sees the synced
objects, and that `repair_uids.py` never rewrites the snapshot.
