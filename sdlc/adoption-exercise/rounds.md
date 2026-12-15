# Plan review rounds
## Cycle 1 (reviewer sonnet; jurors haiku x3, blind)
| id | sev | J1 | J2 | J3 | outcome |
|---|---|---|---|---|---|
| P1 #569 targetEngine default contradicts criterion | bug | keep | keep | keep | survives; fixed |
| P2 merge = release, no approval gate | bug | keep | keep | keep | survives; fixed |
| P3 #555 default flip scope, ratchet, lint | bug | keep | keep | keep | survives; fixed |
| P4 count 35 vs 34, first-hour not testable | nit | keep | keep | keep | survives; fixed |
| P5 #566 unreproducible item conflicts with criterion | nit | keep | keep | keep | survives; fixed |
| P6 dependency sets, #553 wording | nit | keep | keep | keep | survives; fixed |

## Cycle 2 (fresh sonnet reviewer; jurors haiku x3, blind)
| id | sev | J1 | J2 | J3 | outcome |
|---|---|---|---|---|---|
| Q1 first-hour test has no owner / needs #563 | bug | keep | keep | keep | survives; fixed |
| Q2 open record never counts as satisfied during warn phase | bug | keep | keep | keep | survives; fixed |
| Q3 catalogStatus 'documentation' is confirmed | bug | keep | keep | keep | survives; fixed |
| Q4 #576 configurable API base URL missing | bug | keep | keep | keep | survives; fixed |
| Q5 deploy-gate wording self-contradictory | nit | keep | keep | keep | survives; fixed |
| Q6 wait for previous promote run | nit | keep | keep | keep | survives; fixed |
| Q7 split candidates #566/#574 | nit | drop | keep | keep | dropped (nit needs 3 of 3) |

## Cycle 3 (fresh sonnet reviewer; jurors haiku x3, blind)
| id | sev | J1 | J2 | J3 | outcome |
|---|---|---|---|---|---|
| R1 criterion 5 'one default change' vs #577/#554/#553 | bug | keep | keep | keep | survives (2 of 3); fixed |
| R2 'three' prod tests is two; duplicate sentence | nit | keep | keep | keep | fixed (mechanical) |
| R3 count 26 should be 24 (23 of 34) | nit | keep | keep | keep | fixed (mechanical) |
