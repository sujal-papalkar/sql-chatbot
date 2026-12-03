# Final NL2SQL architecture report

## Recommendation

Keep the feature-disabled catalog workflow as the production default. Retain
the deterministic compiler for its supported query families and keep the
supervisor and controlled projection variants available for measured experiments.
Current evidence does not establish the requested 90% accuracy or production
readiness. There is no measured problem that requires a new orchestration
framework or additional infrastructure.

## Runtime audit

| Responsibility | Runtime owner and finding |
|---|---|
| Auth, conversation and masking | The chat entry point enforces role and timeout. The turn workflow loads an authorized conversation, masks names and reuses the encrypted vault. |
| Understanding and short path | Structured intent and authorized identity resolution feed the generative path. Catalog-checked typed plans shortcut supported counts, diagnosis and visit patterns. Some inherited typed plans name specific clinical views. |
| Catalog and retrieval | PostgreSQL metadata, lexical and vector scores, clinical value matches, a reviewed catalog, and foreign-key expansion build a bounded context. Table rank is a ranking signal. A high rank alone gives no guarantee of coverage. |
| Sources and relationships | View lineage and declared foreign keys inform source choice and JOINs. Table-level lineage gives no general proof of column equivalence, population completeness or result grain. |
| SQL and response | Generation or a typed plan produces a candidate. The AST guard enforces schema and authorization. The read-only executor and result checks shape the response. Semantic review in the default path is targeted. The supervisor adds review broadly, with bounded correction and replan. |
| Learning | The admin workflow independently compares approved candidate and reference results. It stores constant-free, schema-derived examples and SQL regression pairs, with catalog-version compatibility checks. The catalog builder embeds eligible examples. |
| Logging | Chat, errors, and supervisor stages emit request-linked observations. Evaluation artifacts contain redacted SQL shapes and no raw result rows. |
| Duplicate or unused paths | The shared agent state module contained invalid Python and was repaired. Agent contracts coexist with request-local graph state in the pipeline. Several helpers in `learning/` overlap with promotion behavior. Removal needs call-site verification and a focused test. |

The branch history shows the clinical schema upgrade, dynamic schema and chat
history, pgvector and guards, and later consolidation. Current uncommitted
changes also include work from another contributor in catalog linking,
requirements, retrieval, prompts, guard and learning. They were preserved.
The repository's inventory and log checks excluded raw clinical values.

```mermaid
flowchart TD
    Q[Authorized masked question] --> U[Conversation and structured intent]
    U -->|Supported request| T[Typed SQL plan]
    U -->|Other requests| R[Catalog retrieval and value linking]
    R --> J[Required fields and JOIN context]
    J --> G[SQL generator]
    T --> S[Deterministic AST guard]
    G --> S
    S -->|Repairable issue| G
    S --> X[Read-only PostgreSQL]
    X --> V[Result validation and response]
    V --> F[Failure capture and reviewed learning]
```

## Root causes and fixes

- **Projection and filtering were conflated.** The previous field check
  counted references anywhere in SQL. The experimental check uses PostgreSQL
  AST lineage for returned fields and accepts aliases and CTEs. It skips
  the default-display contract for count requests, and an aggregate of a field
  cannot satisfy a request to return the field itself.
- **Oracle 3 was invalid.** It constructed a conversation with an invalid UUID
  and accessed outdated value-link attributes. The harness now uses valid
  state, the current value-link contract, reference-derived tables and
  protected columns, sanitized errors and incremental output. Oracle 2 injects
  the verified normalized intent instead of asking the intent model twice.
- **Reference quality matters.** The contact-number golden reference uses
  first and last name. Migration 009 defines the summary display name using
  first, middle and last names. The isolated fixture has one active contact
  and zero differences for either expression, so it cannot reproduce the
  historical 22-row mismatch. The golden reference was left unchanged.
  The next independent fixture revision should add a middle-name case and
  record which display contract the endpoint exposes.
- **Source and value evidence remain incomplete.** A matching label or table
  cannot prove a diagnosis, complication and comorbidity are interchangeable.
  The existing term- and view-scoring heuristics can still merge related
  concepts or favor a partial source. A broader matching stem is insufficient
  evidence for clinical equivalence. Verified terminology and explicit
  source, value, population and grain requirements remain the next priority.
- **Stage metrics were mixed.** Historical execution-success percentages are
  distinct from reference-result accuracy. Historical reports with another
  evaluator or workload are context, with direct comparisons based on the
  matched synthetic traces below.

The projection regression demonstrates the relevant SQL shape. In this
example the filter is retained and the requested concept appears in the result.

```sql
-- Missing the requested output
SELECT f.patient_id
FROM clinical_findings AS f
WHERE f.concept_name IS NOT NULL;

-- Satisfies the output requirement
SELECT f.patient_id, f.concept_name AS term
FROM clinical_findings AS f
WHERE f.concept_name IS NOT NULL;
```

## Files and layout

| File or directory | Change or role |
|---|---|
| `backend/app/pipeline.py` and `backend/app/core/config.py` | Carry projection requirements and independent switches for controlled checking and typed plans. Defaults preserve the existing route. |
| `backend/app/sql/projections.py`, `executor.py` | Verify returned columns before execution and route omissions to the existing bounded correction path. |
| `backend/app/agents/` | Optional typed routing, generation and retrieval contracts, independent verification and provider budgets. Repaired the shared state module import. |
| `backend/app/learning/`, `migrations/018_verified_sql_regressions.sql` | Reviewed promotion and synthetic SQL regression replay. The migration was verified on the isolated fixture during the supervisor work. |
| `backend/evals/oracle_eval.py` | Repair oracle inputs and traces, enforce the synthetic DB, record each completed case. |
| `backend/evals/synthetic_e2e.py` | Matched architecture modes, same-case selection, incremental reports and resume for independent cases. |
| `backend/app/catalog/retrieval.py`, `backend/evals/retrieval_ablation.py` | Add evaluation switches for schema vectors and retrieval-time value evidence. Defaults preserve both. |
| `backend/tests/test_query_requirements.py` | Regression for filters, aliases, CTEs and aggregate expressions, plus 551-table coverage recovery. |
| `AGENTS.md`, `IMPLEMENTATION_STATUS.md` | Continuation and reproduction instructions. |

## Security and release criteria

The comparison retains the same AST guard, clinic constraints and read-only
connection in each mode. The local security selection covers SQL guard, PII vault,
authorization and workflow boundaries. The 551-table check exercises metadata
coverage and shortlist growth in-process. It does not measure end-to-end
performance across a 500-table PostgreSQL deployment.

The full validation gate includes repeated matched final runs, live tenant and
export verification, representative 500+ table workloads and a fresh independently
authored unseen set. Automatic promotion remains limited to structural cases.
A complete live failure-to-embedding-to-regression drill remains open. Keep
golden and unseen examples outside the learning index. The user requested
approval before another long benchmark after development evaluation.

## Oracle isolation

All seven configurations ran on 12 earlier failures. This is a failure-focused
sample, and each model-dependent configuration was sampled once.

| Configuration | Passed |
|---|---:|
| Current end-to-end pipeline | 4/12 |
| Injected reference normalized intent | 2/12 |
| Reference tables and protected columns | 8/12 |
| Reference string value predicates | 6/12 |
| Reference-grounded tables, columns, values and JOIN context | 8/12 |
| Reference SQL through the guard and result verifier | 12/12 |
| Reference rows through the response composer | 12/12 |

The normalized-intent intervention supplies approved wording with a minimal
intent object. It lacks independently authored spans and all structured
clinical requirements, so its score does not establish that intent quality
is irrelevant. The table and full-context configurations bypass parts of
normal orchestration. Four cases still fail with reference-grounded context,
which narrows the next investigation to SQL generation, semantic interpretation,
and fixture coverage. Oracle response scoring checks nonempty text and
numeric fidelity for applicable scalar results. It does not score every
clinical statement. Empty-result equivalence in this diagnostic is row-based.

Evidence: [oracle record](backend/evals/results/oracle_synthetic_current.json).

## Retrieval ablation

The 20-case retrieval-only test supplied questions directly to schema retrieval,
before production intent enrichment, requirement recovery and prompt pruning.
Precision is the mean per-question fraction of retrieved sources tagged
mandatory or optional. Recall is the mean fraction of mandatory sources found.

| Ranking inputs | All mandatory tables | Precision | Recall | Mean latency |
|---|---:|---:|---:|---:|
| Hybrid | 12/20 | 22.4% | 60.0% | 79.9 ms |
| Without schema vectors | 12/20 | 22.4% | 60.0% | 48.3 ms |
| Without retrieval-time value search | 9/20 | 18.0% | 45.0% | 40.2 ms |

This supports retaining value evidence. Schema vectors produced no aggregate
coverage lift on this slice, so their contribution remains unproven on
multilingual and unseen workloads. Few-shot content does not rank schemas
in the current path. Its effect on generation was not isolated here. Lexical,
domain-routing and correction ablations remain open. Tenant and SQL security
controls were unchanged in all variants.

Evidence: [retrieval ablations](backend/evals/results/final_retrieval_ablation.json).

## Learning check

A rolled-back transaction on the authorized synthetic PostgreSQL fixture
verified independent read-only comparison, deduplicated promotion,
structural regression replay, an embedding write from schema-derived wording
and exclusion under a different catalog version. The persistent fixture had
zero approved regression pairs outside that drill. The API tests cover
approval, a mismatched reference and unsafe SQL. The consolidation also
corrected the learning comparator so NULL, blank text, case differences and
typed values are compared distinctly, and limited embedding selection to
compatible feedback examples. The drill does not cover the full failed-chat
to reviewer-approval UI lifecycle.

## Matched architecture comparison

All runs used the same 20 development cases, synthetic fixture, configured
provider, scorer and parallelism of four. A and D were repeated in reverse
order. The matched development results use scoring version 1. The harness
now records scoring version 2 and enforces numeric token boundaries for
future runs. No archived scores or golden references were changed.

| Configuration | Answers | SQL result matches | SQL execution | Avg / P95 | Tokens | LLM calls |
|---|---:|---:|---:|---:|---:|---:|
| [A](backend/evals/results/synthetic_e2e_20261202_110247_8298de56.json) | 10/20 | 10/20 | 13/20 | 9.13 / 19.62 s | 134,737 | 41 |
| [B](backend/evals/results/synthetic_e2e_20261202_110354_890686c9.json) | 9/20 | 9/20 | 13/20 | 11.33 / 32.04 s | 144,048 | 52 |
| [C](backend/evals/results/synthetic_e2e_20261202_110502_87fa0a85.json) | 9/20 | 9/20 | 12/20 | 11.11 / 22.20 s | 173,525 | 52 |
| [D](backend/evals/results/synthetic_e2e_20261202_110610_1cfc774a.json) | 10/20 | 10/20 | 13/20 | 7.97 / 13.66 s | 138,980 | 43 |
| [repeat D](backend/evals/results/synthetic_e2e_20261202_110712_11dd191f.json) | 8/20 | 8/20 | 11/20 | 7.94 / 15.05 s | 128,711 | 39 |
| [repeat A](backend/evals/results/synthetic_e2e_20261202_110803_bdcfb756.json) | 9/20 | 9/20 | 13/20 | 9.37 / 20.20 s | 134,268 | 41 |

A is the existing workflow, B enables independent supervisor review, C
enables controlled projection checks with the deterministic shortcut disabled,
and D combines projection checks with the existing compiler. C versus D is a
limited shortcut ablation. It evaluates supported patterns already implemented
in the compiler. A general clinical-condition compiler remains future work.
Tokens and LLM calls in the table are persisted usage, which excludes embedding
and incomplete provider attempts. The B trace also recorded the request-local
provider budget totals. Separate model verification latency is visible where
recorded, while the timed executor stage also includes guard, repair and SQL.

A and D tied initially at 10/20. The repeats scored 9/20 for A and 8/20 for D.
D was faster in these two runs, but its accuracy gain was absent. A was the
most accurate configuration across the repeatable comparison and remains the
default. The first B run matched 9/20 and cost more recorded model calls than
A. The 18/20 development gate was missed in every run.

Historical full runs passed 90/150 at the best earlier checkpoint, 88/150
with supervisor off, 87/150 with it on, and 84/150 after adding replan and
provider budgets. Those precede the matched comparison. A new full run was
not started for the consolidated version.

Final focused test selection: **50 passed**. This includes SQL guard, RBAC
and export-path tests, PII vault, bounded supervisor recovery, output lineage
and learning equivalence. These are component-level results. The test
scope also includes a catalog coverage case with 551 metadata tables.

## Priorities before another full run

1. Independently author source, clinical-concept, population and result-grain
   requirements for representative hard cases. Use them to separate ambiguous
   wording from incorrect SQL generation and incomplete metadata.
2. Improve metadata-grounded source selection and deterministic projection checks
   together. Repeat the development comparison on failures that reference tables
   and columns actually recovered.
3. Validate explicit absence, missing records and conjunction using separate
   synthetic fixtures. Extend deterministic compilation only where equivalence
   can be proved against independently written references.
4. Recheck the development gate, then obtain approval for a long matched golden
   run, fresh unseen scoring, live tenant checks and 500+ table validation.

## Targeted runtime root-cause pass

The catalog workflow remains the default. The supervisor remains disabled.
This pass changed whole-label binding, conservative source evidence, explicit
field grounding, view-aware lookup planning, and bounded correction without
changing the golden references or clinical fixture.

### Historical trace evidence

| Evidence | First confirmed issue |
|---|---|
| `fd4135f6e5db`, `25ea1795fb04` | Value linking bound a related complication in a diagnosis lookup before retrieval or SQL generation. The count of matching log records is not an error rate because requests can produce multiple records and probes. |
| `25ea1795fb04`, `387f1aa146c0` | Generation produced a view-to-master JOIN. The prior generation rules encouraged lookup JOINs even for projected labels, while the guard prohibited the shape. |
| `c9136b15f536` and other historical contact traces | Successful queries had different source and DISTINCT shapes. Some trace identifiers contain several generation and execution stages, so exact 22-versus-20 attribution is not recoverable from the counts alone. |
| Prior oracle `base_07`, `base_21`, `base_22` | Generation returned out of scope even with reference-grounded schema. Zero catalog row estimates were presented as a reason to avoid otherwise suitable sources. |
| Prior oracle `base_19` | SQL executed successfully but changed the requested clinical filter and record scope, yielding one row against an empty reference result. |

The 14 historical NameError log lines are tracked separately from clinical
semantic failures. Some are associated with older initialization or evaluator
runs. Records with missing correlation IDs cannot be assigned reliably to a
specific live request or unit-test invocation. Current evidence comes from the
new isolated synthetic artifacts.

### Code and component boundaries

- `app/catalog/linking.py` ranks exact, approved and close whole-label matches
  separately from similarity. Related labels can contribute lexical source
  evidence. They cannot supply a bound clinical value without equivalence.
- `app/catalog/requirements.py`, `app/catalog/retrieval.py`,
  `app/sql/generator.py` and `app/pipeline.py` require the complete field label,
  prioritize documented multi-source view lineage when appropriate, and prune
  unrelated optional candidates only for a corroborated single section.
  This preserves existing JOIN expansion and both retrieval channels.
- `app/catalog/prompt_builder.py`, `app/llm/prompts.py` and `app/sql/guard.py`
  separate estimated and actual emptiness, use available source labels, and
  require a declared foreign key to justify a view-to-lookup JOIN. Text-based
  substitutions remain blocked. Contact instructions preserve record grain.
- `app/sql/executor.py` stops a no-op SQL correction when context is unchanged.
  Explicit strongly grounded output fields are checked through projected
  column lineage. A WHERE-only reference doesn't satisfy this check.
- `evals/root_cause_components.py` uses the existing inventory connection in a
  read-only transaction for metadata and the existing clinical read-only engine
  for contact comparisons. The clinical role's metadata denial remains intact.

The contact reference returns one row per active contact attached to an active
patient, with authorized clinic scope applied. The existing fixture contains
one matching row. An independent inline PostgreSQL fixture produced three
contact records, two distinct patient/phone pairs and one patient. This
demonstrates why patient summary or DISTINCT can collapse valid contacts.
The 22- and 20-row historical dataset was not available on the authorized
fixture and no clinical data was changed.

### Stages A and B. Live catalog checks

The [component artifact](backend/evals/results/root_cause_components_final.json)
matched all six expected **binding decisions**. Five probes lacked an exact
catalog label and stayed unresolved. The explicit Type 2 Diabetes Mellitus
label bound successfully. The four broad or noisy diabetes probes recovered
comorbidity source evidence without narrowing the filter. The test does not
certify an exhaustive disease family. The isolated catalog did not include
the historical complication label, so the ranking trap is also covered by
the unit regression with a high-scoring related complication candidate.

All three final grounding probes found a compatible source and expected
column, compared with two of three on the first revision. The measured
change was baseline chemo/radiation moving from one clinic's base table
to the lineage-backed combined view. The surgical-history probe checks a
compatible source and field. It does not certify both clinic branches.

### Stage D. Matched development results

| Checkpoint | E2E | SQL matches | Required tables | Mean / P95 | Tokens | Model calls | Mean prompt tables |
|---|---:|---:|---:|---:|---:|---:|---:|
| [Earlier A first](backend/evals/results/synthetic_e2e_20261202_110247_8298de56.json) | 10/20 | 10/20 | 12/15 | 9.13 / 19.62 s | 134,737 | 41 | 5.47 |
| [Earlier A repeat](backend/evals/results/synthetic_e2e_20261202_110803_bdcfb756.json) | 9/20 | 9/20 | 12/15 | 9.37 / 20.20 s | 134,268 | 41 | 5.47 |
| [First targeted revision, run 1](backend/evals/results/synthetic_e2e_20261202_112419_81da1832.json) | 10/20 | 10/20 | 11/15 | 8.50 / 20.19 s | 130,583 | 41 | 5.27 |
| [First targeted revision, run 2](backend/evals/results/synthetic_e2e_20261202_112514_0c7e12d2.json) | 9/20 | 9/20 | 10/15 | 7.36 / 13.53 s | 131,785 | 42 | 5.00 |
| [Final revision, run 1](backend/evals/results/synthetic_e2e_20261202_112810_dd3aba53.json) | 9/20 | 9/20 | 12/15 | 8.03 / 15.57 s | 116,808 | 39 | 5.47 |
| [Final revision, run 2](backend/evals/results/synthetic_e2e_20261202_112902_0c320138.json) | 11/20 | 11/20 | 12/15 | 6.79 / 12.04 s | 123,091 | 40 | 5.53 |

The final two runs used the same fixture, questions, scorer, mode A and
parallelism of four. The historical rows use the earlier scalar scoring
version, so the before-and-after comparison is descriptive. Diagnostic
oracle and component runs overlapped with some timings. The final runs
used fewer recorded tokens with about the same number of prompt tables.
The traces do not prove a general context-size or latency gain.

The diabetes list and combined-clinic diabetes count recovered after the
source evidence change. The contact plans preserved active contact rows
and omitted DISTINCT in both final runs, but separately projected name
parts where the response contract requires a patient_name field. The
single-row fixture verifies the source and row count for this question,
while the independent inline case demonstrates why the grain matters.

**54 focused tests passed**, including the prior workflow, feedback, PII
vault, request authorization, and SQL guard selection. No 150-case run
was started for this pass.

### Remaining development failures

| Case | Final run 1 | Final run 2 | Last confirmed observation |
|---|---|---|---|
| base_02 | missing expected columns | Pass | returned projection omits reference fields |
| base_04 | missing result | missing result | execution occurred without a scoreable result section |
| base_05 | missing expected columns | missing expected columns | returned projection omits reference fields |
| base_06 | missing result | missing result | no generation trace and no scoreable result section |
| base_07 | missing result | missing result | generation did not produce an executable result |
| base_12 | missing result | Pass | generation did not produce an executable result |
| base_15 | missing expected columns | missing expected columns | required schema missing at retrieval; returned projection omits reference fields |
| base_16 | missing result | missing result | generation did not produce an executable result; required schema missing at retrieval |
| base_17 | missing result | missing result | generation did not produce an executable result |
| base_18 | missing result | missing result | clarification returned; generation did not produce an executable result |
| base_19 | missing result | missing result | no generation trace and no scoreable result section |

The table records the first observed missing requirement or the last
instrumented stage. Where no candidate or result was captured, the trace
cannot distinguish every internal reason for the failure.

### Stage C. Twelve-case oracle rerun

| Intervention | Earlier | First targeted revision | Final |
|---|---:|---:|---:|
| Existing pipeline | 4/12 | 3/12 | 3/12 |
| Reference intent | 2/12 | 4/12 | 2/12 |
| Reference tables and columns | 8/12 | 8/12 | 7/12 |
| Reference values | 6/12 | 6/12 | 5/12 |
| Full reference context | 8/12 | 8/12 | 9/12 |
| Reference SQL guard and result | 12/12 | 12/12 | 12/12 |
| Reference response | 12/12 | 12/12 | 12/12 |

Full-context failures remaining in the final oracle:
- `base_08` returned `missing_expected_fields: patient_name`.
- `base_21` returned `gen_out_of_scope`.
- `base_22` returned `gen_out_of_scope`.

In the earlier failure group, baseline personal medical details and the CKD
case matched their empty references with full context in the final oracle.
Surgical history and chemo/radiation still generated no scoreable result
in this configuration. Independent SQL continued to work on all 12 cases.
The oracle uses one model sample per intervention. Its diagnostic response
score checks nonempty output and scalar fidelity where applicable.

Evidence: [first targeted oracle](backend/evals/results/oracle_root_causes.json)
and [final oracle](backend/evals/results/oracle_root_causes_final.json).

The catalog workflow is still the best supported default. The final runs
show narrower binding, validated component improvements and lower observed
usage. They do not establish consistent answer accuracy improvement or a
path to 90% without further evidence on source coverage and SQL semantics.
Verified clinical terminology, both-clinic source coverage, consistent
patient display projections and absence/conjunction handling are the next
bottlenecks supported by the traces.

## GPT-6.2 Sol semantic grounding and non-empty oracle

The catalog workflow remains active and the supervisor remains disabled.
Only SQL generation defaults to GPT-6.2 Sol. Intent, repair and verification
retain their existing independently configured models.

### Confirmed causes and changes

| File | Change and evidence |
|---|---|
| `backend/evals/oracle_eval.py` | The old full-context oracle executed only the first generated query. It now runs every candidate through the guarded executor, records the final repaired SQL for each, and compares the combined row multiset. A failed or truncated branch and missing reference columns fail the case. Empty-only results do not verify positive source coverage. The legacy table/value diagnostics also now score all generated queries. |
| `backend/evals/semantic_oracle.py` | The dedicated synthetic fixture contains active baseline surgical and treatment records for both RAC and DWC. Existing clinic, hospital and patient relationships remain enforced. Fixture-only row-count metadata is refreshed from actual tables. Batches use separate conversation IDs, bounded parallelism and a deadline under five minutes. |
| `backend/app/catalog/builder.py` | Reviewed PostgreSQL business rules survive catalog rebuilds alongside the existing reviewed descriptions. No new clinical synonym, disease equivalence or relationship was asserted. |
| `backend/app/catalog/requirements.py`, `prompt_builder.py` | Verified view lineage and existing catalog twin groups supply multi-clinic alternatives. Mandatory sources and selected fields are protected during prompt pruning. |
| `backend/app/pipeline.py`, `backend/app/sql/executor.py` | Build a plan with discovered sources, projections, value fields, scope, grouping and catalog relationships. Incomplete coverage gets bounded expansion. Runtime checks required source groups across all final guarded statements. It also rejects fragmented combined counts and omissions in source-specific output contracts. |
| `backend/app/llm/schemas.py`, `prompts.py` | Represent explicit presence, absence and missing documentation separately. Make grounded projections take precedence over optional demographics. Existing verification receives plan requirements for high-risk SQL. |
| `backend/app/core/config.py`, `backend/.env.example` | Default SQL requests to Sol and record its standard pricing estimate so the NOT NULL cost field can retain model-usage rows. The earlier runtime batch had turn-token totals, but Sol call rows were lost before this fix. |
| `backend/tests/test_query_requirements.py` | Add multi-clinic source-union and scorer checks for omitted branches, duplicates, missing projections and empty positive references. |

### Results

| Batch | Verified outcome | Wall time | Measured usage |
|---|---|---:|---|
| Initial corrected non-empty gate | 1/3 | 14.05 s | 9,897 tokens, 3 calls |
| Final corrected non-empty gate | 3/3 | 27.04 s | 13,939 tokens, 6 calls |
| Twelve full-context cases | 5/6 with non-empty references. Four additional empty matches do not verify coverage. Two other empty-reference cases failed. | 49.76 s | 47,759 tokens, 17 calls |
| Twelve automatic-retrieval cases before the implicit scope fix | 2/6 with non-empty references. Six other cases had empty references. | 78.96 s | 80,748 recorded turn tokens. At least 13 persisted calls. Sol call records were missing from the per-call table. |
| Focused runtime surgical-history recheck | 2/2 rows matched, using both clinic source tables | 30.36 s | 18,468 recorded turn tokens. At least 3 persisted calls. |

Mean case latency was 14.44 s for the final three, 8.00 s for the 12 full-context
cases and 12.21 s for automatic retrieval. The old published 9/12 used a
different fixture and a scorer that could pass an empty, incomplete result.
The current 12-case artifact reports nine row matches before excluding four
empty matches. Treat that historical comparison as descriptive.

The diabetes list and baseline treatment answered correctly with full
reference context. Surgical history passed the three-case gate, exhausted
repair on the subsequent full-context repeat, and returned one clinic in
the original runtime run. That runtime turn executed the single DWC query it
received. The missing RAC branch originated in the plan. Unscoped requests
for multiple authorized clinics now use existing twin metadata to require
both branches. The subsequent runtime query was a UNION ALL across RAC and
DWC and matched both reference rows.

Automatic retrieval still omitted expected projection fields in base_02,
base_05 and base_08. Base_19 produced a different row count even under full
context, and base_16 declined generation. These cases still need reviewed
output contracts, better catalog scope and predicate grounding. The
runtime recheck covered only surgical history after that last scope change.
No production clinical records were modified and no 20- or 150-case run
was started. The focused suite passed 56 tests. The evidence does not
establish production readiness or 90 percent accuracy.

### Evidence

- [Initial corrected non-empty gate](backend/evals/results/semantic_oracle_initial_three.json)
- [Final three-case gate](backend/evals/results/semantic_oracle_three.json)
- [Twelve full-context cases](backend/evals/results/semantic_oracle_twelve.json)
- [Automatic retrieval](backend/evals/results/semantic_oracle_runtime.json)
- [Saved runtime usage](backend/evals/results/semantic_oracle_runtime_usage.json)
- [Runtime surgical-history recheck](backend/evals/results/semantic_oracle_runtime_base_21.json)

## Source and output grounding follow-up

This pass keeps GPT-6.2 Sol for SQL generation and leaves the supervisor
disabled. It compares the post-clinic-scope baseline, the existing
full-reference oracle, and the updated automatic-retrieval runs on the
same synthetic fixture. Empty-reference cases remain outside verified
coverage. All 56 focused tests still pass.

| File | Change |
|---|---|
| `app/catalog/requirements.py` | Focus single-section context on grounded views or verified multi-clinic groups when coverage is complete. |
| `app/sql/generator.py` | Keep declared lookup relationships for catalog display fields even when optional clinical context is narrowed. |
| `app/catalog/prompt_builder.py`, `app/catalog/models.py` | Retain required fields, intermediate FK tables and reviewed rules for mandatory tables during budget pruning. Track the tables, columns, relationships and reviewed rule presence actually present in the SQL prompt. |
| `app/pipeline.py`, `app/llm/prompts.py` | Enforce grounded projections independently of the optional focus heuristic. Preserve the patient display contract and evidence labels. A related label can supply a projected evidence field when grounded without becoming an approved filter value. |
| `evals/semantic_oracle.py` | Add targeted and 12-case runtime modes with separate artifacts, clinic row counts, per-result missing columns, catalog-reference source and field diagnostics, and sanitized stage traces. |

Before changes, the failed named outputs were already associated with
sources present in the prompts. The patient list omitted city, contact
output omitted patient identity fields, and the diabetes list omitted its
display name and condition evidence. This is a projection problem in
addition to any retrieval misses elsewhere. A targeted source-pruning
checkpoint recovered the first two outputs and reduced context, but caused
surgical-history validation failures. The earlier failed full-context
surgical query projected raw foreign keys. The narrowed runtime context
removed their verified lookup alternatives. The final revision restores
catalog-declared lookups for display fields without reintroducing unrelated
clinical sections. No guard was weakened.

The fixture catalog has no reviewed business-rule rows for the key
patient, comorbidity, surgery and treatment sources examined here.
Preserving rules under pruning therefore cannot create a clinical rule
that the fixture did not contain.

### Matched results

| Batch | Verified non-empty answers | Wall time | Mean / P95 | Recorded tokens / calls |
|---|---:|---:|---:|---:|
| Post-clinic-fix automatic retrieval, 12 cases | 3/6 | 78.61 s | 12.87 / 35.26 s | 90,882 / 25 |
| Final targeted replays, 5 cases | 4/5 | 37.01 s | 13.09 / 17.15 s | 36,658 / 10 |
| Final automatic retrieval, 12 cases | 5/6 | 77.01 s | 12.44 / 32.62 s | 75,751 / 23 |

The saved full-reference run also verified 5/6 non-empty cases, with a
different failure. It verified base_08 and exhausted repair on base_21.
The final automatic run verified base_21 and still omitted comorbidity_name
on base_08. In the final automatic run, all six non-empty cases had their
identifiable reference tables, physical columns and declared reference JOINs
in the prompt. Required output and complete result checks both passed
five of six. Reviewed rule retention was confirmed in a focused regression,
while no rule exists to assess for the key fixture tables.

Surgical history and baseline chemotherapy/radiation each returned
one independently verified row from RAC and one from DWC. Negative diabetes
also matched two patients per clinic. The diabetes list returned one patient
per clinic but remains a projection failure. Coverage is established for
these tested modules and scopes. It is not established for every clinical
module or visit path.

On the matched 12-case comparison, surgical history went from 3,649 prompt
tokens and four recorded model calls to 2,595 prompt tokens and two calls.
Its case latency went from 24.33 to 11.24 seconds. It passed both final
checks. The full-context repair exhaustion remains historical evidence of
an unstable raw-FK projection, not a new claim of universal reliability.

Six other cases lacked a non-empty reference. The city filter produced
an empty match that did not verify coverage. Baseline personal medical
details exhausted repair. Age-filtered diagnosis and medication queries
declined to answer, and the remaining lookup requests returned no scoreable
result. These cases need populated references and verified clinical output
contracts before counting them toward coverage.

All 56 existing focused tests passed, and the intermediate FK and reviewed
rule pruning regression also passed. No 20- or 150-case benchmark ran.

- [Baseline automatic retrieval](backend/evals/results/semantic_oracle_baseline_runtime_batch.json)
- [Final automatic retrieval with scoped SQL and projection traces](backend/evals/results/semantic_oracle_verified_runtime_batch.json)

## Projection-only fix and populated oracle

The model was already selecting the clinical value on the failed diabetes
case. It exposed it as `matching_comorbidities` instead of the expected
`comorbidity_name`, including when it passed the value through a CTE. The
existing plan had no canonical output-name contract for that evidence.
The guard accepted the alias and the independent scorer reported a
missing column.

`app/pipeline.py` carries catalog-declared display evidence in the existing
plan. `app/sql/projections.py` and `app/sql/executor.py` use SELECT lineage
to validate outputs through aliases, CTEs and every UNION branch. Filter and
JOIN references provide no projection credit. An unambiguous outer alias
for an already projected evidence field can be normalized without changing
values, filters or row grain. Missing planned fields use the existing
bounded repair path. The validator does not require adding a previously
optional label solely because a filter references it.

The focused regression covers renamed outputs, CTE aliases, nested UNION
branches that return NULL in place of a required field, and labels used
just for JOIN conditions. All 57 existing tests and the new regression
passed.

`evals/projection_fixtures.py` populates only the isolated synthetic
database, and independently verifies that each formerly empty reference
returns its intended synthetic patient. Each of the six references now
returns one row. The golden reference queries were unchanged. No model,
retrieval, authorization or architecture setting changed.

- [Diabetes targeted replay](backend/evals/results/semantic_oracle_output_runtime_targeted.json)
- [Independent fixture verification](backend/evals/results/projection_fixture_validation.json)
- [Populated full-context oracle](backend/evals/results/semantic_oracle_output_full_context_batch.json)

| Populated evaluation | Result | Mean / P95 | Tokens / calls |
|---|---:|---:|---:|
| Full-reference context | 9/12 | 7.17 / 24.75 s | 50,941 / 20 provider calls |
| Final automatic retrieval | 8/12 | 13.31 / 29.26 s | 79,790 / 24 recorded model calls |

The targeted diabetes replay matched both clinic rows with the required
catalog output name. On the final runtime batch, all eight returned
answers passed the required-column check. Diabetes, surgical history,
and baseline chemotherapy/radiation each matched one RAC row and one DWC
row. Negative diabetes matched two per clinic.

Automatic retrieval still did not produce scoreable answers for baseline
personal medical details, Carcinoma Breast, Metformin, or CKD. Personal
history exhausted repair. The diagnosis and medication requests declined
to answer, and the CKD response returned no result section. Full-reference
context still declined Metformin, returned an extra CKD row, and exhausted
repair on both generated surgical-history statements.

[Final runtime artifact](backend/evals/results/projection_final/semantic_oracle_final_runtime_batch.json).
