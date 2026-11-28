import asyncio
import asyncpg
from app.config import settings

SYNONYM_DATA = [
    # patient_master
    ("patient", "patient_master", None, 3),
    ("patients", "patient_master", None, 3),
    ("pateint", "patient_master", None, 3),
    ("paient", "patient_master", None, 3),
    ("person", "patient_master", None, 2),
    ("people", "patient_master", None, 2),
    ("age", "patient_master", "birth_date", 3),
    ("years", "patient_master", "birth_date", 2),
    ("old", "patient_master", "birth_date", 2),
    ("minor", "patient_master", "birth_date", 3),
    ("minors", "patient_master", "birth_date", 3),
    ("child", "patient_master", "birth_date", 3),
    ("children", "patient_master", "birth_date", 3),
    ("pediatric", "patient_master", "birth_date", 3),
    ("senior", "patient_master", "birth_date", 3),
    ("seniors", "patient_master", "birth_date", 3),
    ("gender", "patient_master", "gender", 3),
    ("male", "patient_master", "gender", 3),
    ("female", "patient_master", "gender", 3),
    ("women", "patient_master", "gender", 3),
    ("woman", "patient_master", "gender", 3),
    ("men", "patient_master", "gender", 3),
    ("man", "patient_master", "gender", 3),
    ("ladies", "patient_master", "gender", 3),
    ("lady", "patient_master", "gender", 3),
    ("sex", "patient_master", "gender", 3),
    ("birth", "patient_master", "birth_date", 3),
    ("dob", "patient_master", "birth_date", 3),
    ("blood", "patient_master", "blood_group", 3),
    ("active", "patient_master", "current_patient_status", 3),
    ("registered", "patient_master", "created_at", 3),
    ("registration", "patient_master", "rcc_no", 3),
    ("demographics", "patient_master", None, 3),

    # patient_contact_master
    ("contact", "patient_contact_master", "mobile_number", 3),
    ("contacts", "patient_contact_master", "mobile_number", 3),
    ("phone", "patient_contact_master", "mobile_number", 3),
    ("mobile", "patient_contact_master", "mobile_number", 3),
    ("telephone", "patient_contact_master", "mobile_number", 3),
    ("cell", "patient_contact_master", "mobile_number", 3),
    ("call", "patient_contact_master", "mobile_number", 2),
    ("sms", "patient_contact_master", "mobile_number", 2),
    ("number", "patient_contact_master", "mobile_number", 3),
    ("numbers", "patient_contact_master", "mobile_number", 3),
    ("ph", "patient_contact_master", "mobile_number", 3),

    # patient_address_master
    ("address", "patient_address_master", "address", 3),
    ("addresses", "patient_address_master", "address", 3),
    ("city", "patient_address_master", "city", 3),
    ("cities", "patient_address_master", "city", 3),
    ("state", "patient_address_master", "state", 3),
    ("pune", "patient_address_master", "city", 3),
    ("mumbai", "patient_address_master", "city", 3),
    ("delhi", "patient_address_master", "city", 3),
    ("kolhapur", "patient_address_master", "city", 3),
    ("satara", "patient_address_master", "city", 3),
    ("chennai", "patient_address_master", "city", 3),
    ("nagpur", "patient_address_master", "city", 3),
    ("nashik", "patient_address_master", "city", 3),
    ("thane", "patient_address_master", "city", 3),
    ("location", "patient_address_master", "city", 3),
    ("locations", "patient_address_master", "city", 3),
    ("residence", "patient_address_master", "city", 3),
    ("staying", "patient_address_master", "city", 3),
    ("living", "patient_address_master", "city", 3),
    ("live", "patient_address_master", "city", 3),
    ("lives", "patient_address_master", "city", 3),
    ("from", "patient_address_master", "city", 2),
    ("area", "patient_address_master", "city", 3),
    ("postal", "patient_address_master", "pincode", 3),
    ("pincode", "patient_address_master", "pincode", 3),
    ("zip", "patient_address_master", "pincode", 3),
    ("pin", "patient_address_master", "pincode", 3),

    # comorbidity_master & dwc_baseline_comorbidities
    ("comorbidity", "comorbidity_master", "name", 3),
    ("comorbidities", "comorbidity_master", "name", 3),
    ("comorbidity", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("comorbidities", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("condition", "comorbidity_master", "name", 3),
    ("conditions", "comorbidity_master", "name", 3),
    ("condition", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("conditions", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("diabetes", "comorbidity_master", "name", 3),
    ("diabetic", "comorbidity_master", "name", 3),
    ("diabtes", "comorbidity_master", "name", 3),
    ("sugar", "comorbidity_master", "name", 3),
    ("glycemic", "comorbidity_master", "name", 3),
    ("kidney", "comorbidity_master", "name", 3),
    ("renal", "comorbidity_master", "name", 3),
    ("ckd", "comorbidity_master", "name", 3),
    ("hypertension", "comorbidity_master", "name", 3),
    ("hypertensive", "comorbidity_master", "name", 3),
    ("hypertenion", "comorbidity_master", "name", 3),
    ("hypertention", "comorbidity_master", "name", 3),
    ("bp", "comorbidity_master", "name", 3),
    ("blood pressure", "comorbidity_master", "name", 3),
    ("pressure", "comorbidity_master", "name", 3),
    ("chronic", "comorbidity_master", "name", 3),
    ("asthma", "comorbidity_master", "name", 3),
    ("htn", "comorbidity_master", "name", 3),
    ("t2dm", "comorbidity_master", "name", 3),

    ("diabetes", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("diabetic", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("diabtes", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("sugar", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("glycemic", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("kidney", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("renal", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("ckd", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("hypertension", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("hypertensive", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("hypertenion", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("hypertention", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("bp", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("blood pressure", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("pressure", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("chronic", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("htn", "dwc_baseline_comorbidities", "comorbidity_id", 3),
    ("t2dm", "dwc_baseline_comorbidities", "comorbidity_id", 3),

    # disease_master
    ("disease", "disease_master", "name", 3),
    ("diseases", "disease_master", "name", 3),
    ("illness", "disease_master", "name", 3),
    ("disorder", "disease_master", "name", 3),
    ("cancer", "disease_master", "name", 3),
    ("carcinoma", "disease_master", "name", 3),
    ("tumor", "disease_master", "name", 3),
    ("tumour", "disease_master", "name", 3),
    ("neoplasm", "disease_master", "name", 3),
    ("tb", "disease_master", "name", 3),
    ("tuberculosis", "disease_master", "name", 3),

    # dwc_baseline_allopathy_diagnosis
    ("diagnosis", "dwc_baseline_allopathy_diagnosis", "disease_type_id", 3),
    ("diagnoses", "dwc_baseline_allopathy_diagnosis", "disease_type_id", 3),
    ("diagnosed", "dwc_baseline_allopathy_diagnosis", "disease_type_id", 3),
    ("allopathy", "dwc_baseline_allopathy_diagnosis", "disease_type_id", 3),
    ("allopathic", "dwc_baseline_allopathy_diagnosis", "disease_type_id", 3),
    ("staging", "dwc_baseline_allopathy_diagnosis", "disease_stage_id", 3),
    ("grade", "dwc_baseline_allopathy_diagnosis", "disease_gradation_id", 3),
    ("grading", "dwc_baseline_allopathy_diagnosis", "disease_gradation_id", 3),
    ("stage", "dwc_baseline_allopathy_diagnosis", "disease_stage_id", 3),
    ("cancer", "dwc_baseline_allopathy_diagnosis", "disease_type_id", 3),
    ("oncology", "dwc_baseline_allopathy_diagnosis", "disease_type_id", 3),

    # dwc_baseline_ayurvedic_diagnosis
    ("ayurveda", "dwc_baseline_ayurvedic_diagnosis", "remark", 3),
    ("ayurvedic", "dwc_baseline_ayurvedic_diagnosis", "remark", 3),
    ("ayurvidic", "dwc_baseline_ayurvedic_diagnosis", "remark", 3),
    ("dosha", "dwc_baseline_ayurvedic_diagnosis", "dosh_drushti_id", 3),
    ("vata", "dwc_baseline_ayurvedic_diagnosis", "dosh_drushti_id", 3),
    ("pitta", "dwc_baseline_ayurvedic_diagnosis", "dosh_drushti_id", 3),
    ("kapha", "dwc_baseline_ayurvedic_diagnosis", "dosh_drushti_id", 3),
    ("prakriti", "dwc_baseline_ayurvedic_diagnosis", "remark", 3),
    ("nadi", "dwc_baseline_ayurvedic_diagnosis", "remark", 3),
    ("samprapti", "dwc_baseline_ayurvedic_diagnosis", "remark", 3),
    ("panchakarma", "dwc_baseline_ayurvedic_diagnosis", "remark", 3),
    ("ayur", "dwc_baseline_ayurvedic_diagnosis", "remark", 3),

    # dwc_baseline_chemo_radiation
    ("chemo", "dwc_baseline_chemo_radiation", "chemo_radiation_type_id", 3),
    ("chemotherapy", "dwc_baseline_chemo_radiation", "chemo_radiation_type_id", 3),
    ("radiation", "dwc_baseline_chemo_radiation", "chemo_radiation_type_id", 3),
    ("radiotherapy", "dwc_baseline_chemo_radiation", "chemo_radiation_type_id", 3),
    ("cycle", "dwc_baseline_chemo_radiation", "number_of_cycle", 3),
    ("cycles", "dwc_baseline_chemo_radiation", "number_of_cycle", 3),
    ("oncology", "dwc_baseline_chemo_radiation", "chemo_radiation_type_id", 3),
    ("dosage", "dwc_baseline_chemo_radiation", "dosage", 3),

    # dwc_baseline_current_medication
    ("medication", "dwc_baseline_current_medication", "generic_id", 3),
    ("medications", "dwc_baseline_current_medication", "generic_id", 3),
    ("medicine", "dwc_baseline_current_medication", "generic_id", 3),
    ("medicines", "dwc_baseline_current_medication", "generic_id", 3),
    ("meds", "dwc_baseline_current_medication", "generic_id", 3),
    ("drug", "dwc_baseline_current_medication", "generic_id", 3),
    ("drugs", "dwc_baseline_current_medication", "generic_id", 3),
    ("prescription", "dwc_baseline_current_medication", "generic_id", 3),
    ("prescriptions", "dwc_baseline_current_medication", "generic_id", 3),
    ("prescribed", "dwc_baseline_current_medication", "generic_id", 3),
    ("pill", "dwc_baseline_current_medication", "generic_id", 3),
    ("pills", "dwc_baseline_current_medication", "generic_id", 3),
    ("dose", "dwc_baseline_current_medication", "strength", 3),
    ("dosage", "dwc_baseline_current_medication", "strength", 3),
    ("strength", "dwc_baseline_current_medication", "strength", 3),
    ("frequency", "dwc_baseline_current_medication", "frequency_id", 3),
    ("therapy", "dwc_baseline_current_medication", "pathy_type", 3),
    ("pathy", "dwc_baseline_current_medication", "pathy_type", 3),
    ("treatment", "dwc_baseline_current_medication", "pathy_type", 3),
    ("taking", "dwc_baseline_current_medication", "generic_id", 3),
    ("standard", "dwc_baseline_current_medication", "pathy_type", 3),

    # Visit & Follow-up Diagnosis / Symptoms / History
    ("visit", "dwc_visit_allopathy_diagnosis", "disease_type_id", 3),
    ("visits", "dwc_visit_allopathy_diagnosis", "disease_type_id", 3),
    ("visit", "rac_visit_master", "id", 2),
    ("visits", "rac_visit_master", "id", 2),
    ("symptom", "dwc_visit_symptom", None, 3),
    ("symptoms", "dwc_visit_symptom", None, 3),
    ("complaint", "rac_visit_present_complaints", None, 3),
    ("complaints", "rac_visit_present_complaints", None, 3),
    ("stage", "disease_stage_master", "name", 3),
    ("stages", "disease_stage_master", "name", 3),
    ("grade", "disease_grading_master", "name", 3),
    ("grading", "disease_grading_master", "name", 3),
    ("family", "dwc_baseline_family_history", None, 3),
    ("past", "dwc_baseline_past_medical_history", None, 2),
    ("illness", "dwc_baseline_history_present_illness", None, 2),
    ("complication", "disease_complication_master", "name", 3),
    ("complications", "disease_complication_master", "name", 3),
    ("response", "dwc_visit_clinical_response", None, 3),

    # Personal, Marital, Weight, Surgery, Gynec/Obstetric, Follow-up, Tests
    ("marital", "dwc_baseline_personal_medical_details", "marital_status_id", 4),
    ("marital", "marital_status_master", "name", 4),
    ("married", "marital_status_master", "name", 3),
    ("married", "dwc_baseline_personal_medical_details", "marital_status_id", 3),
    ("single", "marital_status_master", "name", 3),
    ("personal", "dwc_baseline_personal_medical_details", None, 3),
    ("allergy", "dwc_baseline_personal_medical_details", "allergy_remark", 3),
    ("weight", "dwc_baseline_weight_history", None, 3),
    ("surgery", "dwc_baseline_surgical_history", None, 3),
    ("surgeries", "dwc_baseline_surgical_history", None, 3),
    ("surgery", "dwc_visit_surgery", None, 3),
    ("surgery", "surgery_master", "name", 3),
    ("panchakarma", "dwc_baseline_panchakarma_history", None, 3),
    ("contraceptive", "dwc_baseline_contraceptive_use", None, 3),
    ("menstrual", "dwc_baseline_menstrual_history", None, 3),
    ("obstetric", "dwc_baseline_obstetric_history", None, 3),
    ("anc", "dwc_visit_anc", None, 3),
    ("pnc", "dwc_visit_pnc", None, 3),
    ("admission", "dwc_visit_admission_records", None, 3),
    ("biochemical", "rac_visit_recommended_biochemical_tests", None, 3),
    ("imaging", "rac_visit_recommended_imaging_tests", None, 3),
    ("consent", "dwc_visit_consent", None, 3),
    ("follow", "dwc_visit_next_follow_up", None, 2),
]

async def init_synonyms_table():
    conn = await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_user,
        password=settings.db_password,
        database=settings.db_name
    )
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS public.chatbot_schema_synonyms (
            id SERIAL PRIMARY KEY,
            keyword VARCHAR(100) NOT NULL,
            target_table VARCHAR(100) NOT NULL,
            target_column VARCHAR(100),
            weight INT DEFAULT 3
        );
        CREATE INDEX IF NOT EXISTS idx_chatbot_schema_synonyms_kw ON public.chatbot_schema_synonyms (LOWER(keyword));
        CREATE INDEX IF NOT EXISTS idx_chatbot_schema_synonyms_tbl ON public.chatbot_schema_synonyms (target_table);
    """)

    # Insert any missing (keyword, target_table) pairs
    existing = await conn.fetch("SELECT keyword, target_table FROM public.chatbot_schema_synonyms;")
    existing_pairs = {(r["keyword"], r["target_table"]) for r in existing}
    to_insert = [row for row in SYNONYM_DATA if (row[0], row[1]) not in existing_pairs]
    if to_insert:
        await conn.executemany("""
            INSERT INTO public.chatbot_schema_synonyms (keyword, target_table, target_column, weight)
            VALUES ($1, $2, $3, $4)
        """, to_insert)
        print(f"Inserted {len(to_insert)} new synonyms into public.chatbot_schema_synonyms.")
    else:
        print(f"Synonyms table is up to date ({len(existing_pairs)} entries).")

    await conn.close()

if __name__ == '__main__':
    asyncio.run(init_synonyms_table())
