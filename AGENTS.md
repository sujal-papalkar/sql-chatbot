# Workspace guidance

Read [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md) and
[historical architecture report](docs/archive/nl2sql/architecture/FINAL_ARCHITECTURE_REPORT.md) before changing
NL2SQL architecture or repeating evaluation.

- Preserve working-tree changes from concurrent contributors. Review the diff and avoid unrelated cleanup.
- Use the isolated synthetic fixture and configured approved provider for live evaluation. Keep the unseen corpus separate from learning and prompt examples.
- Keep authentication, RBAC, PII masking, tenant-scope enforcement, the AST guard, and PostgreSQL read-only execution active in every experiment.
- Compare architecture variants on the same fixture, questions, provider, scorer, and concurrency. Treat SQL execution success and independently verified semantic accuracy as separate metrics.
- Keep the default workflow until a measured variant earns promotion. Request approval before a new long full-benchmark run, as specified in the final evaluation request.
- Save sanitized artifacts. Do not include raw clinical values, result rows, vault contents, provider credentials, or JWTs in evaluation reports.

Keep a distinction between clinical label identity and retrieval evidence.
An approved synonym or verified whole-label match may bind a value. A related
label can help locate a source without establishing equivalence. Preserve
contact-record grain and require verified FK paths for lookup joins.
