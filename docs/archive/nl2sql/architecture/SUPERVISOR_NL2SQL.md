# Experimental NL2SQL supervisor

The experimental route is on `feature/multi-agent-nl2sql`. The existing route
is the default. Set `NL2SQL_SUPERVISOR_ENABLED=true` in the backend environment
to enable the experiment. The feature flag covers context expansion, grounded
field verification, and independent SQL review for the generative path.

```mermaid
flowchart TD
    A[Authenticate and mask question] --> B[Understand intent and resolve context]
    B --> C[Retrieve schema and check coverage]
    C -->|Missing requirements and budget available| C
    C -->|Covered| D[Resolve joins and generate candidate]
    C -->|Uncovered or ambiguous| H[Safe response]
    D --> E[Deterministic SQL guard]
    E --> F[Independent SQL review]
    F -->|Missing context| C
    F -->|SQL defect| D
    F -->|Approved| G[Read-only execution and result checks]
    F -->|Replan once| B
    F -->|Unsafe or ambiguous| H
    G --> H
```

The context-recovery edge from SQL review refreshes the grounded schema and
regenerates the current candidate within the same SQL correction budget.
Verified deterministic clinical plans still use their shorter guarded path.

## Service ownership

- Understanding uses the protected conversation context, structured intent
  and existing authorized patient resolution. It produces no SQL.
- Retrieval uses the existing catalog, value links and reviewed examples.
  A missing requirement triggers a focused search with the existing authorization
  constraints and prompt budget.
- Generation uses the existing SQL generator and correction service. It has
  no database execution authority.
- Verification receives the protected question, structured requirements,
  schema and candidate. It can approve, request context or correction,
  request clarification, reject, or route back to understanding once.
- Execution and result validation remain in the guarded PostgreSQL service.
  Neither model can grant access or change clinic scope.

## Audit and limits

The previous workflow already had LangGraph shells around individual steps.
Its coverage calculation could report missing requirements and still feed
generation. The independent review ran only for selected queries and repairs.
The experiment adds conditional recovery and separate pre-execution review.
A second review of an empty result can accept the empty result or request
bounded correction. It does not compare verified alternate sources automatically.

Existing deterministic clinical plans, authorization rules, catalog caches,
and approved feedback promotion were retained. The deterministic plans still
contain domain-specific schema assumptions, and their removal needs measured
equivalence. This branch adds no hardcoded case routing or database migration.

A request uses the existing API timeout and SQL correction limits.
`NL2SQL_CONTEXT_EXPANSIONS` limits context recovery across the generative turn.
`NL2SQL_VERIFICATION_TOKEN_BUDGET` is a per-query checkpoint on recorded
review and correction tokens. A single permitted model call can cross that
threshold. It does not cap total turn tokens.

Sanitized supervisor decisions go into the rotating `logs/agents.log`.
The existing failure persistence path remains in use. Approval stores a deduplicated
SQL regression alongside a reusable few-shot example only when both reference
and candidate are safe structural SQL. The learning payload excludes the original
question, bound values, and result rows. The prompt uses schema-derived wording.
Examples from another catalog version are excluded from retrieval, including
unversioned historical feedback examples. Catalog rebuild embeds verified examples.

Apply migration `018_verified_sql_regressions.sql` before using the updated
approval workflow. Run `python evals/run_verified_regressions.py --database
rasayu_nlq_eval_44c9f79f` on the synthetic fixture to replay stored SQL pairs.
The runner compares result multisets through the existing guard and read-only
executor. These are SQL regressions. End-to-end regression questions still
require independently authored synthetic wording and fixtures.

A replan retains the same authenticated conversation, original masked question,
and catalog snapshot. It routes through understanding once before regenerating.
The overall API deadline bounds both attempts.

## Evaluate

From the backend directory, use the existing approved provider configuration
and dedicated synthetic database.

```powershell
$env:NL2SQL_SUPERVISOR_ENABLED='true'
python evals/synthetic_e2e.py --database rasayu_nlq_eval_44c9f79f --label supervisor_enabled
python evals/synthetic_e2e.py --database rasayu_nlq_eval_44c9f79f --label supervisor_unseen --golden evals/golden_unseen.yaml --skip-replay
```

Switch the flag off and use the same fixture for baseline comparisons.
Compare answer and SQL-result accuracy together with latency, tokens and
call counts. Historical runs are available under `evals/results/`.

Compare two saved reports from the same dataset and fixture with
`python evals/compare_architectures.py BASELINE.json EXPERIMENT.json`.
The comparison includes case transitions and the average timings of recorded
pipeline steps. These step timings do not separate every model and tool call.

### Existing schema assumptions retained

The patient-count shortcut uses `public.patient_master`. The diagnosis
shortcut uses `public.v_diagnosis_all`, and visit shortcuts use
`v_visit_all` and `v_scheduled_follow_up`. The older diagnosis and visit
plans define RAC and DWC clinic labels. These paths are retained for
compatibility with the measured control and must pass the SQL guard.
The supervisor does not add clinic-specific or disease-specific routes.
Generic catalog coverage currently uses lexical matches and view lineage.
A missing match can still reflect incomplete metadata or a synonym gap.
