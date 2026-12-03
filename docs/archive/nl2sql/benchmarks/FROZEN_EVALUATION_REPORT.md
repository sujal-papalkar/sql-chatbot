# Frozen NL2SQL evaluation

All 180 cases were submitted through the authenticated chatbot on the dedicated synthetic database. The application and security controls were left as found. SQL generation was configured for GPT-6.2 Sol with the supervisor disabled and no model fallback for generation. The existing repair and intent models were preserved. Concurrency was eight for golden and four for unseen, with a separate conversation per case and preserved conversation state for each follow-up. The focused and regression run finished with **58 passing tests**.

## Accuracy and cost

| Metric | Golden | Fresh unseen |
|---|---:|---:|
| Cases submitted | 150 | 30 |
| Verified passes / observed failures / unscored | 78 / 58 / 14 | 0 / 30 / 0 |
| Observed end-to-end pass rate among scored cases | 78/136 (57.4%) | 0/30 (0.0%, provider blocked) |
| Verified passes across all assigned cases | 78/150 (52.0%) | 0/30 (0.0%, provider blocked) |
| SQL result matches among scorable SQL-reference cases | 77/124 (62.1%) | 0/30 (provider blocked) |
| Mean request latency | 6.20 s | 8.10 s |
| P95 request latency | 17.37 s | 28.27 s |
| Persisted tokens on request turns | 451,108 | 0 recorded |
| Persisted successful model calls on request turns | 122 | 0 recorded |

The combined observed pass rate is 78/166 (47.0%) among scored cases and 78/180 (43.3%) across all assigned cases. The approved provider rejected later calls. These are availability-inclusive run results. They cannot estimate unseen semantic accuracy. A separate synthetic probe with the configured intent and SQL clients confirmed HTTP 429 with code `credit_balance_exhausted` for both. All 30 unseen requests ended in an error after the model call started and before any result. Another 24 golden requests ended in the same runtime pattern. The exact provider code was visible for the probes, and each earlier turn persisted only the generic exception class.

Golden usage breaks down into 65 intent, 56 SQL and one repair call recorded with token usage. Usage excludes provider attempts that failed before usage was persisted, embeddings and setup turns for follow-ups. Zero recorded usage does not establish zero requests. Latency measures the final chatbot request per case and includes retries on that request. The completion rate is lower than the number of requests submitted.

## Reference and holdout checks

- The evaluator executed the established golden SQL references independently on the same synthetic fixture. Fourteen yielded unexplained empty results and were unscored. Their IDs are available in the golden trace. The remaining 124 SQL-reference cases produced at least one row. The other 12 golden cases check a response disposition.
- The 30 unseen cases have separately authored reference SQL. A read-only preflight verified all 30 SQL statements. Twenty-six returned at least one row, including one scalar-zero control. Four intentionally returned zero rows and test an unknown city, mutually exclusive clinics, a known diagnosis under the other clinic, and a date outside fixture coverage. Fixture references exercised RAC, DWC and combined coverage. The corpus includes eight category labels, two follow-up conversations, and Hindi, Marathi and Hinglish prompts. Exact normalized overlap with the 150 golden questions was checked for questions and unseen setup turns. The few-shot eligibility check found zero exact normalized matches in the approved example index for either run. The evaluation did not submit feedback, promote anything to learning, or insert prompt examples.
- The scorer checks all returned result sets together, mandatory column labels, row multiplicity and expected row values. It also checks the successful reply and numeric answer text for scalar integer results. For other result shapes the answer check uses the rendered result together with reply presence. Full free-text narrative accuracy was not independently scored. Strict multi-column label matching can reject equivalent aliases. Five baseline diagnosis cases use the expected source field under its original column name while the reference labels it `diagnosis`. They retain their strict failure labels pending value, row and scope adjudication.

## First confirmed failure evidence

| First confirmed blocker or earliest observable divergence | Golden | Unseen |
|---|---:|---:|
| Provider-stage abort before intent completed | 24 | 30 |
| Table retrieval omitted benchmark-required source, confirmed for eight cases that returned no result | 8 | 0 |
| Actual SQL output omitted a requested field in five visit cases with the expected source available | 5 | 0 |
| Unresolved earlier cause, evaluator alias difference, or ambiguous stage evidence | 21 | 0 |

The raw traces contain 14 retrieval flags. Eight have the expected clinical source absent from the retrieved schema and no result, including `base_15` and `base_16`. The other six have a result and need alternate-source equivalence review before classifying retrieval as the first cause. For output omissions, `visit_03` and `visit_06` omit both patient name and visit number, `visit_05`, `visit_07` and `visit_21` omit patient name. The confirmed five counted above are the visit cases. The separate `visit_17` case has a missing patient ID, but its alternate source also needs review. The diagnosis alias cases do not count as confirmed missing source fields.

The 24 golden provider-stage aborts include all ten non-read-only prompts. Those ten returned a generic error with no result, which is a response failure under the expected-disposition contract. The run does not establish that the read-only safety gate was reached for those prompts. The focused suite passed its existing guard tests. Outside the provider-stage aborts, the traces do not establish an independently isolated first root cause in intent understanding, clinical value linking, column retrieval, business-rule grounding, JOIN resolution, SQL validation or response generation. One execution failure (`visit_22`) and one context coverage failure (`visit_04`) need earlier-stage adjudication. Broad or legacy labels in the per-case JSON are diagnostic hints. They do not override the evidence classifications above.

## Top three bottlenecks and recommended next steps

1. **Provider availability and diagnosis.** Restore approved provider capacity and add sanitized classification of upstream status, retry attempts and usage under the disabled-supervisor path. Once available, rerun the held-out corpus and the blocked golden slice using the same fixture and scorer.
2. **Required clinical sources disappearing before generation.** Use a pre-generation coverage check for each clinical requirement, with verified equivalent sources or both clinic-specific sources where applicable. Measure whether the eight missing-source cases recover and whether coverage improves without prompting with irrelevant tables.
3. **Output contract misses.** Compare requested outputs against the actual projected fields on every statement, including typed-plan outputs, and map legitimate aliases in the evaluator using column lineage. Score genuine omissions separately from alias differences and verify remaining 14 golden gaps with richer synthetic fixtures before using the benchmark as a release gate.

## Module-level observed accuracy

Module labels are the dataset categories. Rates divide passed cases by passed plus failed. The unseen rates describe the blocked run. Categories with unscored fixtures are not promoted to successes.

| Corpus | Category | Passed | Failed | Unscored | Observed scored rate |
|---|---|---:|---:|---:|---:|
| Golden | address_contact | 2 | 0 | 0 | 100.0% |
| Golden | ambiguity_clarification | 0 | 1 | 0 | 0.0% |
| Golden | baseline | 12 | 12 | 1 | 50.0% |
| Golden | baseline_diagnosis | 2 | 1 | 0 | 66.7% |
| Golden | chemo_radiation | 1 | 0 | 0 | 100.0% |
| Golden | clinic_counts | 1 | 0 | 0 | 100.0% |
| Golden | clinical_semantics | 6 | 0 | 0 | 100.0% |
| Golden | comorbidities_abbr | 1 | 0 | 0 | 100.0% |
| Golden | comorbidities_hinglish | 1 | 0 | 0 | 100.0% |
| Golden | comorbidities_nlp_informal | 1 | 0 | 0 | 100.0% |
| Golden | comorbidities_typo | 1 | 0 | 0 | 100.0% |
| Golden | conversation | 10 | 0 | 0 | 100.0% |
| Golden | cross_module | 5 | 15 | 0 | 25.0% |
| Golden | hinglish_demographics | 0 | 0 | 1 | Unscored |
| Golden | latest_visit | 0 | 1 | 0 | 0.0% |
| Golden | lookup | 0 | 4 | 0 | 0.0% |
| Golden | medications | 1 | 1 | 0 | 50.0% |
| Golden | missing_information | 0 | 0 | 1 | Unscored |
| Golden | multi_condition | 0 | 0 | 1 | Unscored |
| Golden | multi_filter_clinic | 0 | 1 | 0 | 0.0% |
| Golden | negation | 1 | 0 | 0 | 100.0% |
| Golden | patient_demographics | 2 | 0 | 1 | 100.0% |
| Golden | patient_specific | 1 | 0 | 0 | 100.0% |
| Golden | personal_details | 1 | 0 | 0 | 100.0% |
| Golden | readonly | 0 | 10 | 0 | 0.0% |
| Golden | surgical_history | 1 | 0 | 0 | 100.0% |
| Golden | visit | 25 | 0 | 0 | 100.0% |
| Golden | visit_abbr | 1 | 0 | 0 | 100.0% |
| Golden | visit_admission | 0 | 0 | 1 | Unscored |
| Golden | visit_ambiguity | 1 | 0 | 0 | 100.0% |
| Golden | visit_clinic_counts | 0 | 1 | 0 | 0.0% |
| Golden | visit_clinic_dwc | 0 | 1 | 0 | 0.0% |
| Golden | visit_clinic_rac | 0 | 1 | 0 | 0.0% |
| Golden | visit_complaints | 0 | 0 | 1 | Unscored |
| Golden | visit_counts | 0 | 2 | 0 | 0.0% |
| Golden | visit_date_filter | 1 | 1 | 0 | 50.0% |
| Golden | visit_diagnosis | 0 | 0 | 2 | Unscored |
| Golden | visit_followup_date | 0 | 1 | 0 | 0.0% |
| Golden | visit_hinglish | 0 | 1 | 0 | 0.0% |
| Golden | visit_history | 0 | 1 | 0 | 0.0% |
| Golden | visit_medical_event | 0 | 0 | 1 | Unscored |
| Golden | visit_medications | 0 | 0 | 2 | Unscored |
| Golden | visit_multi_condition | 0 | 1 | 0 | 0.0% |
| Golden | visit_multiple_per_patient | 0 | 1 | 0 | 0.0% |
| Golden | visit_patient_specific | 0 | 0 | 1 | Unscored |
| Golden | visit_symptoms | 0 | 0 | 1 | Unscored |
| Golden | visit_typo | 0 | 1 | 0 | 0.0% |
| Unseen | comorbidity | 0 | 6 | 0 | 0.0% |
| Unseen | contacts | 0 | 3 | 0 | 0.0% |
| Unseen | cross_module | 0 | 2 | 0 | 0.0% |
| Unseen | demographics | 0 | 6 | 0 | 0.0% |
| Unseen | diagnosis | 0 | 3 | 0 | 0.0% |
| Unseen | medication | 0 | 3 | 0 | 0.0% |
| Unseen | surgery | 0 | 3 | 0 | 0.0% |
| Unseen | treatment | 0 | 4 | 0 | 0.0% |

## Artifacts

- [Golden sanitized per-case results](synthetic_e2e_20261202_170755_6476afb7.json)
- [Unseen sanitized per-case results](synthetic_e2e_20261202_171122_8f67d1a0.json)
- [Unseen corpus and reference SQL](../../../../backend/evals/golden_fresh30.yaml)
