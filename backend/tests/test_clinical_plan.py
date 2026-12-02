from app.catalog.models import CatalogColumn, CatalogTable
from app.core.config import settings
from app.llm.schemas import CarriedFilters
from app.sql.clinical_plan import parse_diagnosis_plan, parse_patient_plan, parse_visit_plan
from app.sql.generator import LRUSQLCache
from app.sql.guard import validate_and_rewrite_sql
from app.sql.verifier import verify_result


def catalog_table(name, columns, *, kind="table"):
    return CatalogTable(
        schema_name="public",
        table_name=name,
        kind=kind,
        columns=[
            CatalogColumn(table_name=name, column_name=column, data_type="text")
            for column in columns
        ],
    )


def test_patient_follow_up_preserves_population():
    first = parse_patient_plan("List active patients")
    second = parse_patient_plan("How many is that?", first)
    assert second.operation == "count"
    assert second.status == "active"
    third = parse_patient_plan("What about inactive patients?", second)
    table = catalog_table("patient_master", ["id", "is_active"])
    assert third.compile(table).sql == (
        "SELECT COUNT(p.id) AS patient_count FROM public.patient_master AS p WHERE p.is_active IS FALSE"
    )
    assert parse_patient_plan("List active patients in DWC", first) is None


def test_diagnosis_compilation_requires_and_applies_both_dimensions():
    plan = parse_diagnosis_plan("Show baseline allopathy diagnosis")
    columns = ["patient_id", "clinic_id", "stage", "system", "record_date", "disease_type_name"]
    assert plan.compile(catalog_table("v_diagnosis_all", columns[:-1], kind="view")) is None
    query = plan.compile(catalog_table("v_diagnosis_all", columns, kind="view"))
    assert "d.stage = 'baseline' AND d.system = 'allopathy'" in query.sql


def test_verifier_preserves_zero_and_identical_projected_rows():
    zero = verify_result(
        sql="SELECT COUNT(*) AS count FROM patient_master",
        rows=[{"count": 0}],
        columns=["count"],
    )
    assert zero.rows == [{"count": 0}]
    assert zero.not_found_message is None

    duplicate_labels = [{"visit_type": "Follow-up"}, {"visit_type": "Follow-up"}]
    visits = verify_result(
        sql="SELECT visit_type FROM v_visit_all",
        rows=duplicate_labels,
        columns=["visit_type"],
    )
    assert visits.rows == duplicate_labels


def test_query_cache_isolated_by_generation_context():
    cache = LRUSQLCache()
    args = ("snapshot", "List visits", CarriedFilters(), None)
    assert cache.make_key(*args, "Base tables") != cache.make_key(*args, "Reviewed views")



def test_visit_follow_up_preserves_period_and_changes_grain_and_clinic():
    listed = parse_visit_plan("Show visits at DWC last month")
    counted = parse_visit_plan("How many patients had those visits?", listed)
    switched = parse_visit_plan("What about RAC?", counted)
    table = catalog_table(
        "v_visit_all", ["visit_id", "patient_id", "clinic_id", "visit_date", "clinic_name"], kind="view",
    )
    sql = switched.compile(table).sql
    assert "COUNT(DISTINCT v.patient_id)" in sql
    assert "v.clinic_name = 'RAC'" in sql
    assert "v.visit_date >= DATE_TRUNC('month', CURRENT_DATE)::date - INTERVAL '1 month'" in sql
    assert "v.visit_date < DATE_TRUNC('month', CURRENT_DATE)::date" in sql
    assert parse_visit_plan("Show follow-up visits in RAC") is None



def test_guard_caps_generated_result_size_without_changing_smaller_limits():
    table = catalog_table("patient_master", ["id"])
    guard_kwargs = {
        "role": "doctor",
        "catalog_tables": {"patient_master": table},
        "one_to_many_tables": set(),
    }
    sql = "SELECT id FROM public.patient_master"
    assert validate_and_rewrite_sql(f"{sql} LIMIT {settings.max_rows + 1}", **guard_kwargs).endswith(
        f"LIMIT {settings.max_rows}"
    )
    assert validate_and_rewrite_sql(f"{sql} LIMIT 1", **guard_kwargs).endswith("LIMIT 1")



def test_schedules_use_the_schedule_date_and_count_schedule_rows():
    plan = parse_visit_plan("Could you count scheduled f/us for DWC tomorrow?")
    assert plan.source == "scheduled"
    table = catalog_table("v_scheduled_follow_up", ["clinic_id", "patient_id", "clinic_name", "scheduled_date"], kind="view")
    query = plan.compile(table)
    assert "COUNT(*) AS scheduled_follow_up_count" in query.sql
    assert "v.scheduled_date >= CURRENT_DATE + 1" in query.sql
    assert "v.scheduled_date < CURRENT_DATE + 2" in query.sql
    assert "v.clinic_name = 'DWC'" in query.sql
    assert parse_visit_plan("What about RAC?", plan).source == "scheduled"



def test_diagnosis_patient_count_remains_distinct_and_scoped():
    plan = parse_diagnosis_plan("Can you count patients with visit ayurveda diagnoses at RAC?")
    columns = ["clinic_name", "patient_id", "clinic_id", "stage", "system"]
    query = plan.compile(catalog_table("v_diagnosis_all", columns, kind="view"))
    assert "COUNT(DISTINCT d.patient_id)" in query.sql
    assert "d.stage = 'visit' AND d.system = 'ayurvedic' AND d.clinic_name = 'RAC'" in query.sql



def test_scheduled_period_and_recorded_date_do_not_cross():
    visits = parse_visit_plan("Please show me visits at DWC today.")
    schedule = parse_visit_plan("Please give me upcoming follow-ups at DWC.")
    table = catalog_table(
        "v_visit_all", ["visit_id", "patient_id", "clinic_id", "visit_date", "visit_type", "clinic_name"], kind="view",
    )
    assert "v.visit_date >= CURRENT_DATE" in visits.compile(table).sql
    assert "v.visit_date < CURRENT_DATE + 1" in visits.compile(table).sql
    assert schedule.period == "upcoming"
    assert schedule.compile(table) is None



def test_dwc_and_rac_share_a_statement_shape_with_separate_bound_values():
    dwc = parse_visit_plan("Count recorded visits in DWC today")
    rac = parse_visit_plan("Count recorded visits in RAC today")
    table = catalog_table(
        "v_visit_all", ["visit_id", "patient_id", "clinic_id", "visit_date", "clinic_name"], kind="view",
    )
    dwc_query = dwc.compile(table, bind_values=True)
    rac_query = rac.compile(table, bind_values=True)
    assert dwc_query.sql == rac_query.sql
    assert "v.clinic_name = $1" in dwc_query.sql
    assert dwc_query._parameters == ("DWC",)
    assert rac_query._parameters == ("RAC",)
    guarded = validate_and_rewrite_sql(
        dwc_query.sql, role="doctor", catalog_tables={"v_visit_all": table}, one_to_many_tables=set(),
    )
    assert "v.clinic_name = $1" in guarded
