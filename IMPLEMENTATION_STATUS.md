# NL2SQL implementation status

The catalog-driven workflow uses typed clinical plans where supported and the
configured intent and SQL models for other queries. SQL generation defaults to
GPT-6.2 Sol. The experimental supervisor has been retired. Existing query
planning and projection settings are independent of that experiment.

- `backend/app/pipeline.py` runs the authenticated, masked turn workflow.
- `backend/app/catalog/` discovers sources, links values, checks coverage and builds JOIN context.
- `backend/app/sql/` plans, generates, guards, repairs, executes and checks SQL results.
- `backend/app/learning/` supports reviewed example promotion and failure capture.
- `backend/app/export/` supports PDF, Excel and Word.

## Evaluation

Use the configured approved provider and the isolated synthetic database.
The default workflow is mode A. Run the existing regression tests from
`backend` with `python -m pytest`. Live integration tests require the
authorized synthetic fixture and approved provider.

The 150-case and 30-case corpora remain in `backend/evals/`. Reproduce the
default pipeline with `python evals/synthetic_e2e.py --database <synthetic-db>
--mode A --skip-replay`. The unseen corpus uses
`--golden evals/golden_fresh30.yaml`. A new long live run needs approval.
The targeted oracle remains available through `python evals/semantic_oracle.py
--three-only`.

The [frozen evaluation](docs/archive/nl2sql/benchmarks/FROZEN_EVALUATION_REPORT.md)
and [historical architecture report](docs/archive/nl2sql/architecture/FINAL_ARCHITECTURE_REPORT.md)
preserve the prior findings. Historical supervisor experiments are archived
for comparison.
