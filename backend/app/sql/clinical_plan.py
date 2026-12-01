"""Deterministic plans for explicitly supported clinical questions."""
from __future__ import annotations

import re
from typing import ClassVar, Literal

from pydantic import BaseModel

from app.catalog.models import CatalogTable
from app.llm.schemas import SQLQueryItem


def _normalize_question(message: str) -> str:
    question = " ".join(message.casefold().strip().rstrip("?.!").split())
    return re.sub(r"^(?:please |can you |could you )+", "", question)


_COUNT_WORDING = {"how many", "count", "number of", "total number of"}
_QUERY_VERB = r"how many|count|number of|total number of|show(?: me)?|list|display|give me"


class PatientQueryPlan(BaseModel):
    operation: Literal["count", "list"]
    status: Literal["active", "inactive", "all"]

    table_name: ClassVar[str] = "patient_master"

    @property
    def title(self) -> str:
        return {"active": "Active patients", "inactive": "Inactive patients", "all": "All patients"}[self.status]

    def compile(self, table: CatalogTable) -> SQLQueryItem | None:
        if (table.schema_name, table.table_name) != ("public", "patient_master"):
            return None
        required = {"id", "is_active"}
        if self.operation == "list":
            required.update(("first_name", "last_name"))
        if not required.issubset({column.column_name for column in table.columns}):
            return None
        where = {"active": " WHERE p.is_active IS TRUE", "inactive": " WHERE p.is_active IS FALSE", "all": ""}[self.status]
        projection = "COUNT(p.id) AS patient_count"
        order = ""
        if self.operation == "list":
            projection = "p.id AS patient_id, CONCAT_WS(' ', p.first_name, p.last_name) AS patient_name"
            order = " ORDER BY p.id"
        return SQLQueryItem(
            title=self.title if self.operation == "list" else f"{self.title} count",
            sql=f"SELECT {projection} FROM public.patient_master AS p{where}{order}",
            counts="records",
        )


def parse_patient_plan(message: str, previous: PatientQueryPlan | None = None) -> PatientQueryPlan | None:
    question = _normalize_question(message)
    if previous:
        if question in {"how many is that", "how many are there", "how many patients was that"}:
            return previous.model_copy(update={"operation": "count"})
        if question in {"list them", "show them", "show me the list"}:
            return previous.model_copy(update={"operation": "list"})
        if question in {"what about inactive patients", "what about active patients"}:
            status = "inactive" if "inactive" in question else "active"
            return previous.model_copy(update={"status": status})

    match = re.fullmatch(
        rf"({_QUERY_VERB}) (?:the )?(active|inactive|all) patients"
        r"(?: (?:are registered|are there))?",
        question,
    )
    if not match:
        return None
    operation = "count" if match[1] in _COUNT_WORDING else "list"
    return PatientQueryPlan(operation=operation, status=match[2])


class DiagnosisQueryPlan(BaseModel):
    stage: Literal["baseline", "visit"]
    system: Literal["allopathy", "ayurvedic"]
    operation: Literal["list", "count", "count_patients"] = "list"
    clinic: Literal["DWC", "RAC"] | None = None
    table_name: ClassVar[str] = "v_diagnosis_all"
    status: ClassVar[str] = "active"

    def compile(self, table: CatalogTable) -> SQLQueryItem | None:
        if (table.schema_name, table.table_name, table.kind) != ("public", self.table_name, "view"):
            return None
        label = "disease_type_name" if self.system == "allopathy" else "ayurvedic_nidan_name"
        required = {"patient_id", "clinic_id", "stage", "system"}
        if self.operation == "list":
            required.update(("record_date", label))
        if self.clinic:
            required.add("clinic_name")
        if not required.issubset({column.column_name for column in table.columns}):
            return None
        predicate = f"d.stage = '{self.stage}' AND d.system = '{self.system}'"
        title = f"{self.stage.capitalize()} {self.system} diagnoses"
        if self.clinic:
            predicate += f" AND d.clinic_name = '{self.clinic}'"
            title += f" in {self.clinic}"
        order = ""
        if self.operation == "count":
            projection = "COUNT(*) AS diagnosis_count"
        elif self.operation == "count_patients":
            projection = "COUNT(DISTINCT d.patient_id) AS patient_count"
            title = f"Patients with {title.lower()}"
        else:
            projection = f"d.patient_id, d.{label} AS diagnosis, d.record_date"
            order = f" ORDER BY d.record_date DESC NULLS LAST, d.patient_id, d.{label}"
        return SQLQueryItem(
            title=title,
            sql=f"SELECT {projection} FROM public.v_diagnosis_all AS d WHERE {predicate}{order}",
        )


def parse_diagnosis_plan(message: str) -> DiagnosisQueryPlan | None:
    question = _normalize_question(message)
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

    def compile(self, table: CatalogTable) -> SQLQueryItem | None:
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
        if self.clinic:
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
        return SQLQueryItem(
            title=title, sql=f"SELECT {projection} FROM public.{self.table_name} AS v{where}{order}",
        )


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
