"""Populate existing empty references with independently checked synthetic rows."""
from pathlib import Path
import json

from app.core.db import get_pool, run_readonly_query


EMPTY_CASES = {"base_04", "base_06", "base_07", "base_15", "base_16", "base_19"}


async def seed_projection_fixtures(database, cases, output: Path):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        if await conn.fetchval("SELECT current_database()") != database or database != "rasayu_nlq_eval_44c9f79f":
            raise RuntimeError("Only the authorized synthetic fixture can be populated.")
        patients = {}
        for clinic in ("RAC", "DWC"):
            patient = await conn.fetchrow(
                """
                SELECT p.id, p.clinic_id, c.hospital_id
                FROM public.patient_master p JOIN public.clinic_master c ON c.id=p.clinic_id
                WHERE p.first_name='Fixture' AND p.is_active AND upper(c.clinic_name)=$1
                ORDER BY p.id LIMIT 1
                """, clinic,
            )
            if patient is None:
                raise RuntimeError("Missing known synthetic patient.")
            patients[clinic] = patient

        rac, dwc = patients["RAC"], patients["DWC"]
        existing = await conn.fetchval("SELECT id FROM public.patient_master WHERE rcc_no=$1", "RCC-RAC-2026-001")
        if existing is not None and existing != rac["id"]:
            raise RuntimeError("Registration code is already assigned to another fixture patient.")
        await conn.execute(
            "UPDATE public.patient_master SET rcc_no=$1 WHERE id=$2 AND first_name='Fixture'",
            "RCC-RAC-2026-001", rac["id"],
        )
        await conn.execute(
            """
            INSERT INTO public.patient_address_master (id, patient_id, city, is_primary, is_active)
            VALUES (-621001, $1, 'Pune', TRUE, TRUE) ON CONFLICT (id) DO NOTHING
            """, rac["id"],
        )
        await conn.execute(
            """
            INSERT INTO dwc.dwc_baseline_personal_medical_details (id, hospital_id, clinic_id, patient_id)
            VALUES (-621002, $1, $2, $3) ON CONFLICT (id) DO NOTHING
            """, dwc["hospital_id"], dwc["clinic_id"], dwc["id"],
        )
        await conn.execute(
            """
            INSERT INTO public.disease_group_master (id, hospital_id, clinic_id, code, name)
            VALUES (-621003,$1,$2,'FIXTURE-621003','Synthetic evaluation group') ON CONFLICT (id) DO NOTHING
            """, dwc["hospital_id"], dwc["clinic_id"],
        )
        await conn.execute(
            """
            INSERT INTO public.disease_type_master (id, hospital_id, clinic_id, disease_group_id, name)
            VALUES (-621004,$1,$2,-621003,'Carcinoma Breast') ON CONFLICT (id) DO NOTHING
            """, dwc["hospital_id"], dwc["clinic_id"],
        )
        await conn.execute(
            """
            INSERT INTO dwc.dwc_baseline_allopathy_diagnosis (id, hospital_id, clinic_id, patient_id, disease_type_id)
            VALUES (-621005,$1,$2,$3,-621004) ON CONFLICT (id) DO NOTHING
            """, dwc["hospital_id"], dwc["clinic_id"], dwc["id"],
        )
        await conn.execute(
            """
            INSERT INTO public.medicine_generic_master (id, hospital_id, clinic_id, name)
            VALUES (-621006,$1,$2,'Metformin') ON CONFLICT (id) DO NOTHING
            """, dwc["hospital_id"], dwc["clinic_id"],
        )
        await conn.execute(
            """
            INSERT INTO dwc.dwc_baseline_current_medication (id, hospital_id, clinic_id, patient_id, generic_id)
            VALUES (-621007,$1,$2,$3,-621006) ON CONFLICT (id) DO NOTHING
            """, dwc["hospital_id"], dwc["clinic_id"], dwc["id"],
        )
        await conn.execute(
            """
            INSERT INTO public.comorbidity_master (id, hospital_id, clinic_id, name)
            VALUES (-621008,$1,$2,'CKD') ON CONFLICT (id) DO NOTHING
            """, dwc["hospital_id"], dwc["clinic_id"],
        )
        await conn.execute(
            """
            INSERT INTO dwc.dwc_baseline_comorbidities (id, hospital_id, clinic_id, patient_id, comorbidity_id)
            VALUES (-621009,$1,$2,$3,-621008) ON CONFLICT (id) DO NOTHING
            """, dwc["hospital_id"], dwc["clinic_id"], dwc["id"],
        )
    checks = {}
    for cid in sorted(EMPTY_CASES):
        _, rows = await run_readonly_query(cases[cid]["expected_sql"], check_explain=False)
        patient = rac if cid in {"base_04", "base_06"} else dwc
        if not any(row.get("patient_id") == patient["id"] for row in rows):
            raise RuntimeError(f"{cid} reference did not return its independently specified synthetic patient.")
        checks[cid] = {"reference_rows": len(rows), "seeded_clinic_id": patient["clinic_id"]}
    output.write_text(json.dumps(checks, indent=2), encoding="utf-8")
