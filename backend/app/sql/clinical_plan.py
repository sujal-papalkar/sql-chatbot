"""Deterministic plans for explicitly supported clinical questions."""
from __future__ import annotations

import re
from typing import ClassVar, Literal

from pydantic import BaseModel

from app.catalog.models import CatalogFK, CatalogTable
from app.llm.schemas import SQLQueryItem


def _normalize_question(message: str) -> str:
    question = " ".join(message.casefold().strip().rstrip("?.!").split())
    return re.sub(r"^(?:please |can you |could you )+", "", question)


_COUNT_WORDING = {"how many", "count", "number of", "total number of"}
_QUERY_VERB = r"how many|count|number of|total number of|show(?: me)?|list|display|give me"


class PatientQueryPlan(BaseModel):
    operation: Literal["count", "list"]
    status: Literal["active", "inactive", "all"]
    clinics: tuple[str, ...] = ()
    group_by_clinic: bool = False

    table_name: ClassVar[str] = "patient_master"

    @property
    def title(self) -> str:
        return {"active": "Active patients", "inactive": "Inactive patients", "all": "All patients"}[self.status]

    def compile(
        self, table: CatalogTable,
        clinic_source: tuple[CatalogTable, CatalogFK, str] | None = None,
    ) -> SQLQueryItem | None:
        if (table.schema_name, table.table_name) != ("public", "patient_master"):
            return None
        required = {"id", "is_active"}
        if self.operation == "list":
            required.update(("first_name", "last_name"))
        if not required.issubset({column.column_name for column in table.columns}):
            return None
        conditions = {"active": ["p.is_active IS TRUE"], "inactive": ["p.is_active IS FALSE"], "all": []}[self.status]
        projection = "COUNT(p.id) AS patient_count"
        order = ""
        if self.operation == "list":
            projection = "p.id AS patient_id, CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name"
            order = " ORDER BY p.id"
        join = ""
        group = ""
        if self.clinics or self.group_by_clinic:
            if clinic_source is None:
                return None
            lookup, relation, label = clinic_source
            identifiers = [lookup.schema_name, lookup.table_name, label, relation.src_column, relation.dst_column]
            if not all(re.fullmatch(r"[a-z_][a-z0-9_]*", name) for name in identifiers):
                return None
            join = (
                f' JOIN "{lookup.schema_name}"."{lookup.table_name}" c'
                f' ON c."{relation.dst_column}" = p."{relation.src_column}"'
            )
            if self.clinics:
                placeholders = ", ".join(f"${i}" for i in range(1, len(self.clinics) + 1))
                conditions.append(f'LOWER(c."{label}") IN ({placeholders})')
            if self.group_by_clinic:
                projection = f'c."{label}" AS clinic_name, {projection}'
                group = f' GROUP BY c."{label}" ORDER BY c."{label}"'
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        title = self.title if self.operation == "list" else f"{self.title} count"
        if self.clinics:
            title += " in " + " and ".join(name.upper() for name in self.clinics)
        item = SQLQueryItem(
            title=title, sql=f"SELECT {projection} FROM public.patient_master AS p{join}{where}{group}{order}",
            counts="records",
        )
        item._parameters = self.clinics
        return item


def _clinic_scope(phrase: str, clinic_names: set[str]) -> tuple[str, ...] | None:
    def without_generic_words(text: str) -> str:
        return re.sub(r"\b(?:the|clinics?|clinc|clinicn|clininc)\b", "", text).strip()

    if phrase in clinic_names:
        return (phrase,)
    scope = without_generic_words(phrase)
    if scope == "both":
        return tuple(sorted(clinic_names)) if len(clinic_names) == 2 else None
    if scope == "all":
        return tuple(sorted(clinic_names)) or None
    parts = [part.strip() for part in re.split(r"\s*(?:,|\band\b)\s*", phrase)]
    names = tuple(dict.fromkeys(part if part in clinic_names else without_generic_words(part) for part in parts))
    return names if names and all(name in clinic_names for name in names) else None


def parse_patient_plan(
    message: str, previous: PatientQueryPlan | None = None, *, clinic_names: set[str] | None = None,
) -> PatientQueryPlan | None:
    question = _normalize_question(message)
    if previous:
        follow_up = re.fullmatch(r"(?:what about|same for|how many are in|(?:only )?in) (.+)", question)
        if follow_up and clinic_names:
            clinics = _clinic_scope(follow_up[1], clinic_names)
            if clinics is not None:
                return previous.model_copy(update={"clinics": clinics})
        if question in {"how many is that", "how many are there", "how many patients was that"}:
            return previous.model_copy(update={"operation": "count"})
        if question in {"list them", "show them", "show me the list"}:
            return previous.model_copy(update={"operation": "list", "group_by_clinic": False})
        if question in {"what about inactive patients", "what about active patients"}:
            status = "inactive" if "inactive" in question else "active"
            return previous.model_copy(update={"status": status})
    match = re.fullmatch(
        rf"({_QUERY_VERB}) (?:the )?(?:(active|inactive|all) )?patients?"
        r"(?: (?:are )?(?:registered|there|present))?(?: (?:in|at|across) (.+?))?(?: (by|per) clinic)?",
        question,
    )
    if not match:
        return None
    operation = "count" if match[1] in _COUNT_WORDING else "list"
    if not match[2] and operation != "count":
        return None
    clinics = _clinic_scope(match[3], clinic_names or set()) if match[3] else ()
    if clinics is None or (match[4] and operation != "count"):
        return None
    return PatientQueryPlan(operation=operation, status=match[2] or "active", clinics=clinics, group_by_clinic=bool(match[4]))


class DiagnosisQueryPlan(BaseModel):
    stage: Literal["baseline", "visit"] | None = None
    system: Literal["allopathy", "ayurvedic"] | None = None
    operation: Literal["list", "count", "count_patients"] = "list"
    clinic: Literal["DWC", "RAC"] | None = None
    table_name: ClassVar[str] = "v_diagnosis_all"
    status: ClassVar[str] = "active"

    def compile(self, table: CatalogTable, *, bind_values: bool = False) -> SQLQueryItem | None:
        if (table.schema_name, table.table_name, table.kind) != ("public", self.table_name, "view"):
            return None
        label = (
            "disease_type_name" if self.system == "allopathy"
            else ("ayurvedic_nidan_name" if self.system == "ayurvedic" else "disease_type_name")
        )
        required = {"patient_id", "clinic_id", "stage", "system"}
        if self.operation == "list":
            required.update(("record_date", label))
            if self.system is None:
                required.add("ayurvedic_nidan_name")
        if self.clinic:
            required.add("clinic_name")
        if not required.issubset({column.column_name for column in table.columns}):
            return None
        predicates: list[str] = []
        parameters: tuple[str, ...] = ()
        if self.stage:
            if bind_values:
                parameters += (self.stage,)
                predicates.append(f"d.stage = ${len(parameters)}")
            else:
                predicates.append(f"d.stage = '{self.stage}'")
        if self.system:
            if bind_values:
                parameters += (self.system,)
                predicates.append(f"d.system = ${len(parameters)}")
            else:
                predicates.append(f"d.system = '{self.system}'")
        title_parts = [p for p in (self.stage, self.system or "allopathy and ayurvedic", "diagnoses") if p]
        title = " ".join(title_parts).capitalize()
        if self.clinic:
            if bind_values:
                parameters += (self.clinic,)
                predicates.append(f"d.clinic_name = ${len(parameters)}")
            else:
                predicates.append(f"d.clinic_name = '{self.clinic}'")
            title += f" in {self.clinic}"
        where_clause = f" WHERE {' AND '.join(predicates)}" if predicates else ""
        order = ""
        from_clause = "public.v_diagnosis_all AS d"
        if self.operation == "count":
            projection = "COUNT(*) AS diagnosis_count"
        elif self.operation == "count_patients":
            projection = "COUNT(DISTINCT d.patient_id) AS patient_count"
            title = f"Patients with {title.lower()}"
        else:
            col_names = {column.column_name for column in table.columns}
            diag_cols = (
                "d.stage, d.system, d.disease_type_name, d.ayurvedic_nidan_name"
                if self.system is None
                else f"d.{label}"
            )
            if {"clinic_name", "diagnosis_year"}.issubset(col_names):
                from_clause = (
                    "public.v_diagnosis_all AS d "
                    "JOIN public.patient_master AS p ON d.patient_id = p.id"
                )
                projection = (
                    f"d.patient_id, CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name, "
                    f"d.clinic_name, {diag_cols}, d.diagnosis_year, d.record_date"
                )
            else:
                projection = f"d.patient_id, {diag_cols}, d.record_date"
            order = f" ORDER BY d.record_date DESC NULLS LAST, d.patient_id, d.{label}"
        item = SQLQueryItem(
            title=title,
            sql=f"SELECT {projection} FROM {from_clause}{where_clause}{order}",
        )
        item._parameters = parameters
        return item


def parse_diagnosis_plan(message: str) -> DiagnosisQueryPlan | None:
    question = _normalize_question(message)
    both_match = re.fullmatch(
        rf"({_QUERY_VERB}) (?:all )?(?:(baseline|visit) )?"
        r"(?:allopathy and ayurvedic|ayurvedic and allopathy) diagnos(?:is|es)"
        r"(?: for all patients)?(?: (?:in|at|for) (dwc|rac))?",
        question,
    )
    if both_match:
        return DiagnosisQueryPlan(
            stage=both_match[2] or None,
            system=None,
            operation="count" if both_match[1] in _COUNT_WORDING else "list",
            clinic=both_match[3].upper() if both_match[3] else None,
        )
    match = re.fullmatch(
        rf"({_QUERY_VERB}) (?:all )?(patients with )?(baseline|visit) "
        r"(allopathy|allopathic|ayurveda|ayurvedic) diagnos(?:is|es)(?: (?:in|at|for) (dwc|rac))?",
        question,
    )
    if not match:
        return None
    operation = "list"
    if match[1] in _COUNT_WORDING:
        operation = "count_patients" if match[2] else "count"
    elif match[2]:
        # Listing patients requires one row per patient and the requested display fields.
        return None
    return DiagnosisQueryPlan(
        stage=match[3],
        system="allopathy" if match[4].startswith("allo") else "ayurvedic",
        operation=operation,
        clinic=match[5].upper() if match[5] else None,
    )


class VisitQueryPlan(BaseModel):
    operation: Literal["count", "list", "count_patients"]
    clinic: Literal["DWC", "RAC"] | None = None
    period: Literal["today", "tomorrow", "this week", "last month", "this month", "next month", "upcoming"] | None = None
    source: Literal["recorded", "scheduled"] = "recorded"
    status: ClassVar[str] = "active"

    @property
    def table_name(self) -> str:
        return "v_scheduled_follow_up" if self.source == "scheduled" else "v_visit_all"

    def compile(self, table: CatalogTable, *, bind_values: bool = False) -> SQLQueryItem | None:
        if (table.schema_name, table.table_name, table.kind) != ("public", self.table_name, "view"):
            return None
        scheduled = self.source == "scheduled"
        date_col = "scheduled_date" if scheduled else "visit_date"
        listed_columns = (
            ("schedule_source", "schedule_id", "patient_id", "scheduled_date", "clinic_name")
            if scheduled else ("visit_id", "patient_id", "visit_date", "visit_type", "clinic_name")
        )
        required = {"clinic_id", "patient_id"}
        if self.operation == "list":
            required.update(listed_columns)
        elif self.operation == "count" and not scheduled:
            required.add("visit_id")
        if self.clinic:
            required.add("clinic_name")
        if self.period:
            required.add(date_col)
        if not required.issubset({column.column_name for column in table.columns}):
            return None

        entity = "Scheduled follow-ups" if scheduled else "Recorded visits"
        if self.operation == "count":
            projection = "COUNT(*) AS scheduled_follow_up_count" if scheduled else "COUNT(DISTINCT v.visit_id) AS visit_count"
            title = f"{entity} count"
        elif self.operation == "count_patients":
            projection = "COUNT(DISTINCT v.patient_id) AS patient_count"
            title = f"Patients with {entity.lower()}"
        else:
            projection = ", ".join(f"v.{column}" for column in listed_columns)
            title = entity

        predicates = []
        parameters: tuple[str, ...] = ()
        if self.clinic:
            if bind_values:
                predicates.append("v.clinic_name = $1")
                parameters = (self.clinic,)
            else:
                predicates.append(f"v.clinic_name = '{self.clinic}'")
            title += f" in {self.clinic}"
        if self.period:
            month = "DATE_TRUNC('month', CURRENT_DATE)::date"
            week = "DATE_TRUNC('week', CURRENT_DATE)::date"
            bounds = {
                "today": ("CURRENT_DATE", "CURRENT_DATE + 1"),
                "tomorrow": ("CURRENT_DATE + 1", "CURRENT_DATE + 2"),
                "this week": (week, f"{week} + 7"),
                "last month": (f"{month} - INTERVAL '1 month'", month),
                "this month": (month, f"{month} + INTERVAL '1 month'"),
                "next month": (f"{month} + INTERVAL '1 month'", f"{month} + INTERVAL '2 months'"),
                "upcoming": ("CURRENT_DATE", None),
            }
            start, end = bounds[self.period]
            predicates.append(f"v.{date_col} >= {start}")
            if end:
                predicates.append(f"v.{date_col} < {end}")
            title += f" ({self.period})"
        where = " WHERE " + " AND ".join(predicates) if predicates else ""
        order = ""
        if self.operation == "list":
            order = (
                " ORDER BY v.scheduled_date, v.schedule_source, v.schedule_id"
                if scheduled else " ORDER BY v.visit_date DESC NULLS LAST, v.visit_id DESC"
            )
        item = SQLQueryItem(
            title=title, sql=f"SELECT {projection} FROM public.{self.table_name} AS v{where}{order}",
        )
        item._parameters = parameters
        return item


_VISIT_PERIOD = r"today|tomorrow|this week|last month|this month|next month"


def parse_visit_plan(message: str, previous: VisitQueryPlan | None = None) -> VisitQueryPlan | None:
    question = _normalize_question(message)
    question = re.sub(r"\b(?:f/u|fu|follow up)(?=s?\b)", "follow-up", question)
    if previous:
        if question in {"how many is that", "how many are there", "how many visits was that", "how many visits were there"}:
            if previous.source == "recorded" or "visits" not in question:
                return previous.model_copy(update={"operation": "count"})
        if question in {"how many patients was that", "how many patients had those visits"}:
            return previous.model_copy(update={"operation": "count_patients"})
        if question in {"list them", "show them", "list those visits", "show those visits"}:
            return previous.model_copy(update={"operation": "list"})
        change = re.fullmatch(rf"(?:what about|same for) (?:(dwc|rac)(?: ({_VISIT_PERIOD}))?|({_VISIT_PERIOD}))", question)
        if change:
            return VisitQueryPlan(
                operation=previous.operation,
                clinic=change[1].upper() if change[1] else previous.clinic,
                period=change[2] or change[3] or previous.period,
                source=previous.source,
            )
    fu_records = re.fullmatch(
        rf"({_QUERY_VERB}) (?:the )?(?:all )?(?:(dwc|rac) )?follow-up visits? records(?: (?:in|at|for) (dwc|rac))?(?: ({_VISIT_PERIOD}))?",
        question,
    )
    if fu_records:
        return VisitQueryPlan(
            operation="count" if fu_records[1] in _COUNT_WORDING else "list",
            clinic=(fu_records[2] or fu_records[3]).upper() if (fu_records[2] or fu_records[3]) else None,
            period=fu_records[4] or None,
            source="recorded",
        )
    match = re.fullmatch(
        rf"({_QUERY_VERB}) "
        r"(?:the )?(?:all )?(recorded visits|patient visits|visits|scheduled follow-ups?|upcoming follow-ups?)"
        rf"(?: are there)?(?: (?:in|at|for) (dwc|rac))?(?: ({_VISIT_PERIOD}))?",
        question,
    )
    if not match:
        return None
    source = "scheduled" if "follow-up" in match[2] else "recorded"
    return VisitQueryPlan(
        operation="count" if match[1] in _COUNT_WORDING else "list",
        clinic=match[3].upper() if match[3] else None,
        period=match[4] or ("upcoming" if match[2].startswith("upcoming") else None),
        source=source,
    )
