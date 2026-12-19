---
name: ras-engine-validation
description: Compare geometry preprocessing, plan pre-compute, or unsteady solving against native HEC-RAS on one user model, and prepare a public equivalence receipt submission.
shared_corpus: true
harness_scope: shared
source_owner: gpt-cmdr
security_review: internal
---

# Validate a Rust engine stage

1. Identify the exact project, plan, selected stage, and accessible native
   runtime. Start with HEC-RAS 7.0.2 when available, then use 6.6 or 6.4.1 for
   requested and supported comparisons. Preserve the source model's units,
   projection, and datums. Use a self-contained project with relative
   references and a short local work path outside the source.
2. Initialize a separate `RasPrj` with the selected HEC-RAS version. Call
   `RasEngineValidation.validate_geometry`, `validate_precompute`, or
   `validate_unsteady` with that project and plan. Use an explicit Rust CLI
   path if discovery cannot find the engine. For geometry, set
   `RAS_COMMANDER_PREPROCESS_SCRIPTS` to the matching release's scripts directory
   when the executable ships separately. Keep the run folders local.
3. Report the exact receipt status, runtime and engine identities, compared
   stage, and any refusal keys. Read the local Python result to diagnose paths
   and compare values against the explicitly stated tolerance. Report an
   incomplete or timed-out native reference as `native_incomplete` with its
   recorded reason. Report missing datasets or hard links on a verified
   reference as `mismatch` and identify the local HDF path.
4. For a requested submission, confirm the model and its inputs are public
   and shareable. Use `python scripts/validate_engine_receipts.py --add <receipt>`
   and then run the script with `--check`. Review the generated receipt and
   `engine-equivalence-interim.md`. Include the public model revision, plan
   selection, engine versions, result, and units and rationale for any L2
   bounds in the draft PR. Keep model files, logs, private names, and local
   paths out of the contribution. Open a public PR only when authorized.

The repository guide is `docs/engine-equivalence/index.md`. Use the
`ras-commander-contributing` skill for coding defects exposed by validation.
