# Release candidate hardening (2026-12-13)

Based on PR #29, d9fa07ee. This change is an additional draft, not a production deployment.

- Production analyses use current evidence instead of portfolio-level advisory reuse. An unexpected historical analysis cannot execute in a new production workflow. Historical materiality reuse is explicitly non-executable. The existing reservation, conditional-write, and GSC baseline checks remain intact.
- Responses adapters request the same output cap used by inference reservations. The cap is included in cache identity. Provider compliance and actual input-token accounting still require live verification; no guaranteed hard dollar cap is claimed.
- Opportunity refreshes serialize and protect owner decisions. Superseded incidents can recur under new IDs without overwriting history. Authorized and completed evidence snapshots are not silently rewritten. Detail retrieval is by primary key.
- Outcome attribution now requires an explicit opportunity_mutations relationship; legacy writes remain unlinked. Null metrics stay missing and position improvements use the correct direction.
- No production credentials, deployments, WordPress writes, or main-branch changes are included.

Remaining release blockers: the authorized mission dispatcher must create the explicit execution relationship transactionally (including crash recovery), and implement typed technical recovery via verified adapters rather than weakening the GSC gate. Per-site analysis, pre-connect egress enforcement, patch-based implementation, causal measurement, connector commissioning, and credential rotation are not complete. Do not enable production writes on this basis.

Validation: new regressions are included; require CI, staging and live read-only acceptance before merging. Existing release candidate's green CI is not evidence that these changes pass.
