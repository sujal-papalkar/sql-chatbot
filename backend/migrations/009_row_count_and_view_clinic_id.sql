-- 009_row_count_and_view_clinic_id.sql
-- Fix 1: Add row_count and row_count_updated_at to chatbot.catalog_tables.
-- Fix 5: Expose clinic_id on all unified clinical views so clinic-scoped users can query views safely.

ALTER TABLE chatbot.catalog_tables
    ADD COLUMN IF NOT EXISTS row_count BIGINT NULL,
    ADD COLUMN IF NOT EXISTS row_count_updated_at TIMESTAMPTZ NULL;

-- Cross-Clinic Clinical Views for Rasayu SQL Chatbot
-- Run as database admin/migration step against rasayu_DB.

DROP VIEW IF EXISTS public.v_chemo_radiation_all CASCADE;
DROP VIEW IF EXISTS public.v_latest_visit CASCADE;
DROP VIEW IF EXISTS public.v_visit_all CASCADE;
DROP VIEW IF EXISTS public.v_medication_all CASCADE;
DROP VIEW IF EXISTS public.v_comorbidity_all CASCADE;
DROP VIEW IF EXISTS public.v_diagnosis_all CASCADE;
DROP VIEW IF EXISTS public.v_patient_summary CASCADE;
DROP VIEW IF EXISTS public.v_current_medications CASCADE;

-- 1. Patient Summary: strictly ONE row per active patient (no fan-out joins)
CREATE OR REPLACE VIEW public.v_patient_summary AS
SELECT
    pm.id AS patient_id,
    pm.rcc_no,
    CONCAT_WS(' ', pm.first_name, pm.middle_name, pm.last_name) AS patient_name,
    pm.gender,
    pm.birth_date,
    EXTRACT(YEAR FROM AGE(CURRENT_DATE, pm.birth_date))::INT AS age_years,
    pm.blood_group,
    pm.current_patient_status,
    pm.phone_number,
    pm.clinic_id,
    cm.clinic_name,
    msm.name AS marital_status,
    addr.city,
    addr.state,
    pm.is_active
FROM public.patient_master pm
LEFT JOIN public.clinic_master cm ON pm.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.marital_status_master msm ON pm.marital_status_id = msm.id AND msm.is_active = TRUE
LEFT JOIN LATERAL (
    SELECT pam.city, pam.state
    FROM public.patient_address_master pam
    WHERE pam.patient_id = pm.id
      AND pam.is_active = TRUE
    ORDER BY pam.is_primary DESC NULLS LAST, pam.id ASC
    LIMIT 1
) addr ON TRUE
WHERE pm.is_active = TRUE;

-- 2. Allopathy + Ayurvedic Diagnoses across DWC & RAC, Baseline & Visit
CREATE OR REPLACE VIEW public.v_diagnosis_all AS
-- DWC Baseline Allopathy
SELECT
    d.patient_id,
    d.clinic_id,
    COALESCE(cm.clinic_name, 'DWC') AS clinic_name,
    'baseline'::text AS stage,
    'allopathy'::text AS system,
    dgrp.name AS disease_group_name,
    dtm.name AS disease_type_name,
    dstm.name AS disease_subtype_name,
    dsm.name AS disease_stage_name,
    dgm.name AS disease_grading_name,
    NULL::text AS ayurvedic_nidan_name,
    NULL::text AS avastha_name,
    NULL::text AS dosha_drushti_name,
    d.diagnosis_year,
    d.date_of_diagnosis AS record_date,
    d.remarks
FROM dwc.dwc_baseline_allopathy_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.disease_group_master dgrp ON d.disease_group_id = dgrp.id AND dgrp.is_active = TRUE
LEFT JOIN public.disease_type_master dtm ON d.disease_type_id = dtm.id AND dtm.is_active = TRUE
LEFT JOIN public.disease_subtype_master dstm ON d.disease_subtype_id = dstm.id AND dstm.is_active = TRUE
LEFT JOIN public.disease_stage_master dsm ON d.disease_stage_id = dsm.id AND dsm.is_active = TRUE
LEFT JOIN public.disease_grading_master dgm ON d.disease_gradation_id = dgm.id AND dgm.is_active = TRUE
WHERE d.is_active = TRUE

UNION ALL

-- DWC Visit Allopathy
SELECT
    d.patient_id,
    d.clinic_id,
    COALESCE(cm.clinic_name, 'DWC') AS clinic_name,
    'visit'::text AS stage,
    'allopathy'::text AS system,
    dgrp.name AS disease_group_name,
    dtm.name AS disease_type_name,
    dstm.name AS disease_subtype_name,
    dsm.name AS disease_stage_name,
    dgm.name AS disease_grading_name,
    NULL::text AS ayurvedic_nidan_name,
    NULL::text AS avastha_name,
    NULL::text AS dosha_drushti_name,
    d.diagnosis_year,
    d.date_of_diagnosis AS record_date,
    d.remarks
FROM dwc.dwc_visit_allopathy_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.disease_group_master dgrp ON d.disease_group_id = dgrp.id AND dgrp.is_active = TRUE
LEFT JOIN public.disease_type_master dtm ON d.disease_type_id = dtm.id AND dtm.is_active = TRUE
LEFT JOIN public.disease_subtype_master dstm ON d.disease_subtype_id = dstm.id AND dstm.is_active = TRUE
LEFT JOIN public.disease_stage_master dsm ON d.disease_stage_id = dsm.id AND dsm.is_active = TRUE
LEFT JOIN public.disease_grading_master dgm ON d.gradation_id = dgm.id AND dgm.is_active = TRUE
WHERE d.is_active = TRUE

UNION ALL

-- RAC Baseline Allopathy
SELECT
    d.patient_id,
    d.clinic_id,
    COALESCE(cm.clinic_name, 'RAC') AS clinic_name,
    'baseline'::text AS stage,
    'allopathy'::text AS system,
    dgrp.name AS disease_group_name,
    dtm.name AS disease_type_name,
    dstm.name AS disease_subtype_name,
    dsm.name AS disease_stage_name,
    dgm.name AS disease_grading_name,
    NULL::text AS ayurvedic_nidan_name,
    NULL::text AS avastha_name,
    NULL::text AS dosha_drushti_name,
    d.diagnosis_year,
    d.date_of_diagnosis AS record_date,
    d.remark AS remarks
FROM rac.rac_baseline_allopathy_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.disease_group_master dgrp ON d.disease_group_id = dgrp.id AND dgrp.is_active = TRUE
LEFT JOIN public.disease_type_master dtm ON d.disease_type_id = dtm.id AND dtm.is_active = TRUE
LEFT JOIN public.disease_subtype_master dstm ON d.disease_subtype_id = dstm.id AND dstm.is_active = TRUE
LEFT JOIN public.disease_stage_master dsm ON d.disease_stage_id = dsm.id AND dsm.is_active = TRUE
LEFT JOIN public.disease_grading_master dgm ON d.disease_grading_id = dgm.id AND dgm.is_active = TRUE
WHERE d.is_active = TRUE

UNION ALL

-- RAC Visit Allopathy
SELECT
    d.patient_id,
    d.clinic_id,
    COALESCE(cm.clinic_name, 'RAC') AS clinic_name,
    'visit'::text AS stage,
    'allopathy'::text AS system,
    dgrp.name AS disease_group_name,
    dtm.name AS disease_type_name,
    dstm.name AS disease_subtype_name,
    dsm.name AS disease_stage_name,
    dgm.name AS disease_grading_name,
    NULL::text AS ayurvedic_nidan_name,
    NULL::text AS avastha_name,
    NULL::text AS dosha_drushti_name,
    d.diagnosis_year,
    d.date_of_diagnosis AS record_date,
    d.remark AS remarks
FROM rac.rac_visit_allopathy_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.disease_group_master dgrp ON d.disease_group_id = dgrp.id AND dgrp.is_active = TRUE
LEFT JOIN public.disease_type_master dtm ON d.disease_type_id = dtm.id AND dtm.is_active = TRUE
LEFT JOIN public.disease_subtype_master dstm ON d.disease_subtype_id = dstm.id AND dstm.is_active = TRUE
LEFT JOIN public.disease_stage_master dsm ON d.disease_stage_id = dsm.id AND dsm.is_active = TRUE
LEFT JOIN public.disease_grading_master dgm ON d.disease_grading_id = dgm.id AND dgm.is_active = TRUE
WHERE d.is_active = TRUE

UNION ALL

-- DWC Baseline Ayurvedic
SELECT
    d.patient_id,
    d.clinic_id,
    COALESCE(cm.clinic_name, 'DWC') AS clinic_name,
    'baseline'::text AS stage,
    'ayurvedic'::text AS system,
    NULL::text, NULL::text, NULL::text, NULL::text, NULL::text,
    anm.name AS ayurvedic_nidan_name,
    avm.name AS avastha_name,
    ddm.name AS dosha_drushti_name,
    NULL::integer AS diagnosis_year,
    d.created_on::date AS record_date,
    d.remark AS remarks
FROM dwc.dwc_baseline_ayurvedic_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.ayurvedic_nidan_master anm ON d.ayurvedic_nidan_id = anm.id AND anm.is_active = TRUE
LEFT JOIN public.avastha_master avm ON d.avastha_id = avm.id AND avm.is_active = TRUE
LEFT JOIN public.dosha_drushti_master ddm ON d.dosh_drushti_id = ddm.id AND ddm.is_active = TRUE
WHERE d.is_active = TRUE

UNION ALL

-- DWC Visit Ayurvedic
SELECT
    d.patient_id,
    d.clinic_id,
    COALESCE(cm.clinic_name, 'DWC') AS clinic_name,
    'visit'::text AS stage,
    'ayurvedic'::text AS system,
    NULL::text, NULL::text, NULL::text, NULL::text, NULL::text,
    anm.ayurvedic_nidan_name,
    avm.avastha_name,
    ddm.dosha_drushti_name,
    NULL::integer AS diagnosis_year,
    d.created_on::date AS record_date,
    d.remark AS remarks
FROM dwc.dwc_visit_ayurvedic_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS ayurvedic_nidan_name
    FROM public.ayurvedic_nidan_master x WHERE x.id = ANY(d.ayurvedic_nidan_id) AND x.is_active = TRUE
) anm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS avastha_name
    FROM public.avastha_master x WHERE x.id = ANY(d.avastha_id) AND x.is_active = TRUE
) avm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS dosha_drushti_name
    FROM public.dosha_drushti_master x WHERE x.id = ANY(d.dosha_drushti_id) AND x.is_active = TRUE
) ddm ON TRUE
WHERE d.is_active = TRUE

UNION ALL

-- RAC Baseline Ayurvedic
SELECT
    d.patient_id,
    d.clinic_id,
    COALESCE(cm.clinic_name, 'RAC') AS clinic_name,
    'baseline'::text AS stage,
    'ayurvedic'::text AS system,
    NULL::text, NULL::text, NULL::text, NULL::text, NULL::text,
    anm.ayurvedic_nidan_name,
    avm.avastha_name,
    ddm.dosha_drushti_name,
    NULL::integer AS diagnosis_year,
    d.created_on::date AS record_date,
    d.remark AS remarks
FROM rac.rac_baseline_ayurvedic_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS ayurvedic_nidan_name
    FROM public.ayurvedic_nidan_master x WHERE x.id = ANY(d.ayurvedic_nidan_id) AND x.is_active = TRUE
) anm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS avastha_name
    FROM public.avastha_master x WHERE x.id = ANY(d.avastha_id) AND x.is_active = TRUE
) avm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS dosha_drushti_name
    FROM public.dosha_drushti_master x WHERE x.id = ANY(d.dosha_drushti_id) AND x.is_active = TRUE
) ddm ON TRUE
WHERE d.is_active = TRUE

UNION ALL

-- RAC Visit Ayurvedic
SELECT
    d.patient_id,
    d.clinic_id,
    COALESCE(cm.clinic_name, 'RAC') AS clinic_name,
    'visit'::text AS stage,
    'ayurvedic'::text AS system,
    NULL::text, NULL::text, NULL::text, NULL::text, NULL::text,
    anm.ayurvedic_nidan_name,
    avm.avastha_name,
    ddm.dosha_drushti_name,
    NULL::integer AS diagnosis_year,
    d.created_on::date AS record_date,
    d.remark AS remarks
FROM rac.rac_visit_ayurvedic_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS ayurvedic_nidan_name
    FROM public.ayurvedic_nidan_master x WHERE x.id = ANY(d.ayurvedic_nidan_id) AND x.is_active = TRUE
) anm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS avastha_name
    FROM public.avastha_master x WHERE x.id = ANY(d.avastha_id) AND x.is_active = TRUE
) avm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS dosha_drushti_name
    FROM public.dosha_drushti_master x WHERE x.id = ANY(d.dosha_drushti_id) AND x.is_active = TRUE
) ddm ON TRUE
WHERE d.is_active = TRUE;

-- 3. Comorbidities across DWC & RAC, Baseline & Visit
CREATE OR REPLACE VIEW public.v_comorbidity_all AS
SELECT
    c.patient_id,
    c.clinic_id,
    COALESCE(cl.clinic_name, 'DWC') AS clinic_name,
    'baseline'::text AS stage,
    cm.name AS comorbidity_name,
    ccm.name AS complication_name,
    c.month_of_diagnosis,
    c.year_of_diagnosis,
    c.duration_at_baseline,
    c.comment
FROM dwc.dwc_baseline_comorbidities c
JOIN public.comorbidity_master cm ON c.comorbidity_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.comorbidity_complication_master ccm ON c.complications_id = ccm.id AND ccm.is_active = TRUE
LEFT JOIN public.clinic_master cl ON c.clinic_id = cl.id AND cl.is_active = TRUE
WHERE c.is_active = TRUE

UNION ALL

SELECT
    c.patient_id,
    c.clinic_id,
    COALESCE(cl.clinic_name, 'DWC') AS clinic_name,
    'visit'::text AS stage,
    cm.name AS comorbidity_name,
    ccm.name AS complication_name,
    c.month_of_diagnosis,
    c.year_of_diagnosis,
    c.duration_at_baseline,
    c.comment
FROM dwc.dwc_visit_comorbidity c
JOIN public.comorbidity_master cm ON c.comorbidity_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.comorbidity_complication_master ccm ON c.complication_id = ccm.id AND ccm.is_active = TRUE
LEFT JOIN public.clinic_master cl ON c.clinic_id = cl.id AND cl.is_active = TRUE
WHERE c.is_active = TRUE

UNION ALL

SELECT
    c.patient_id,
    c.clinic_id,
    COALESCE(cl.clinic_name, 'RAC') AS clinic_name,
    'baseline'::text AS stage,
    cm.name AS comorbidity_name,
    ccm.name AS complication_name,
    c.month_of_diagnosis,
    c.year_of_diagnosis,
    c.duration_at_baseline,
    c.comment
FROM rac.rac_baseline_comorbidities c
JOIN public.comorbidity_master cm ON c.comorbidity_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.comorbidity_complication_master ccm ON c.complications_of_comorbidity_id = ccm.id AND ccm.is_active = TRUE
LEFT JOIN public.clinic_master cl ON c.clinic_id = cl.id AND cl.is_active = TRUE
WHERE c.is_active = TRUE

UNION ALL

SELECT
    c.patient_id,
    c.clinic_id,
    COALESCE(cl.clinic_name, 'RAC') AS clinic_name,
    'visit'::text AS stage,
    cm.name AS comorbidity_name,
    ccm.name AS complication_name,
    c.month_of_diagnosis,
    c.year_of_diagnosis,
    c.duration_at_baseline,
    c.comment
FROM rac.rac_visit_comorbidities c
JOIN public.comorbidity_master cm ON c.comorbidity_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.comorbidity_complication_master ccm ON c.complications_of_comorbidity_id = ccm.id AND ccm.is_active = TRUE
LEFT JOIN public.clinic_master cl ON c.clinic_id = cl.id AND cl.is_active = TRUE
WHERE c.is_active = TRUE;

-- 4. Current Medications (DWC) with resolved master names & array side_effects
CREATE OR REPLACE VIEW public.v_medication_all AS
SELECT
    med.patient_id,
    med.clinic_id,
    COALESCE(cl.clinic_name, 'DWC') AS clinic_name,
    med.pathy_type,
    mgm.name AS generic_name,
    mbm.name AS brand_name,
    mfm.name AS form_name,
    mfreq.name AS frequency_name,
    med.strength,
    su.name AS strength_unit,
    med.duration,
    du.name AS duration_unit,
    se.side_effects,
    med.remark
FROM dwc.dwc_baseline_current_medication med
LEFT JOIN public.clinic_master cl ON med.clinic_id = cl.id AND cl.is_active = TRUE
LEFT JOIN public.medicine_generic_master mgm ON med.generic_id = mgm.id AND mgm.is_active = TRUE
LEFT JOIN public.medicine_brand_master mbm ON med.brand_id = mbm.id AND mbm.is_active = TRUE
LEFT JOIN public.medicine_form_master mfm ON med.form_id = mfm.id AND mfm.is_active = TRUE
LEFT JOIN public.medicine_frequency_master mfreq ON med.frequency_id = mfreq.id AND mfreq.is_active = TRUE
LEFT JOIN public.medicine_unit_master su ON med.strength_unit_id = su.id AND su.is_active = TRUE
LEFT JOIN public.duration_unit_master du ON med.duration_unit_id = du.id AND du.is_active = TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT msem.name, ', ' ORDER BY msem.name) AS side_effects
    FROM public.medicine_side_effect_master msem
    WHERE msem.id = ANY(med.side_effect_id)
      AND msem.is_active = TRUE
) se ON TRUE
WHERE med.is_active = TRUE;

-- 5. Visits across DWC & RAC
CREATE OR REPLACE VIEW public.v_visit_all AS
SELECT
    dvh.patient_id,
    dvh.clinic_id,
    COALESCE(cl.clinic_name, 'DWC') AS clinic_name,
    dvh.visit_id,
    NULL::integer AS visit_no,
    dvh.created_on::date AS visit_date,
    'DWC Follow-Up'::text AS visit_type,
    vmm.name AS mode_of_consultation
FROM dwc.dwc_visit_header dvh
LEFT JOIN public.clinic_master cl ON dvh.clinic_id = cl.id AND cl.is_active = TRUE
LEFT JOIN public.visit_mode_master vmm ON dvh.consultation_mode_id = vmm.id AND vmm.is_active = TRUE
WHERE dvh.is_active = TRUE

UNION ALL

SELECT
    rvm.patient_id,
    rvm.clinic_id,
    COALESCE(cl.clinic_name, 'RAC') AS clinic_name,
    rvm.id AS visit_id,
    rvm.visit_no,
    rvm.visit_date,
    rvm.visit_type,
    vmm.name AS mode_of_consultation
FROM rac.rac_visit_master rvm
LEFT JOIN public.clinic_master cl ON rvm.clinic_id = cl.id AND cl.is_active = TRUE
LEFT JOIN public.visit_mode_master vmm ON rvm.mode_of_consultation_id = vmm.id AND vmm.is_active = TRUE
WHERE rvm.is_active = TRUE;

-- 6. Latest Visit per Patient across both clinics
CREATE OR REPLACE VIEW public.v_latest_visit AS
SELECT DISTINCT ON (v.patient_id)
    v.patient_id,
    v.clinic_id,
    v.clinic_name,
    v.visit_id,
    v.visit_no,
    v.visit_date,
    v.visit_type,
    v.mode_of_consultation
FROM public.v_visit_all v
ORDER BY v.patient_id, v.visit_date DESC NULLS LAST, v.visit_id DESC;

-- 7. Chemotherapy & Radiation History across DWC & RAC, Baseline & Visit
CREATE OR REPLACE VIEW public.v_chemo_radiation_all AS
SELECT
    c.patient_id,
    c.clinic_id,
    COALESCE(cm.clinic_name, 'DWC') AS clinic_name,
    'baseline'::text AS stage,
    crm.name AS chemo_radiation_type,
    drm.name AS drug_regimen_name,
    cbm.name AS brand_name,
    c.cycle_no,
    c.day,
    c.start_date,
    c.end_date,
    c.strength::numeric AS strength,
    c.duration::numeric AS duration,
    rm.name AS route_name,
    resp.name AS response_name,
    c.remark
FROM dwc.dwc_baseline_chemo_radiation c
LEFT JOIN public.clinic_master cm ON c.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.chemotherapy_radiation_master crm ON c.chemo_radiation_type_id = crm.id AND crm.is_active = TRUE
LEFT JOIN public.drug_regimen_master drm ON c.drug_regimen_id = drm.id AND drm.is_active = TRUE
LEFT JOIN public.chemo_radiation_brand_master cbm ON c.brand_id = cbm.id AND cbm.is_active = TRUE
LEFT JOIN public.route_master rm ON c.route_id = rm.id AND rm.is_active = TRUE
LEFT JOIN public.chemo_radiation_response_master resp ON c.response_id = resp.id AND resp.is_active = TRUE
WHERE c.is_active = TRUE

UNION ALL

SELECT
    c.patient_id,
    c.clinic_id,
    COALESCE(cm.clinic_name, 'DWC') AS clinic_name,
    'visit'::text AS stage,
    crm.name AS chemo_radiation_type,
    drm.name AS drug_regimen_name,
    c.brand::text AS brand_name,
    c.cycle_no,
    c.day,
    c.start_date,
    c.end_date,
    c.strength_value::numeric AS strength,
    c.duration_value::numeric AS duration,
    rm.name AS route_name,
    resp.name AS response_name,
    c.remark
FROM dwc.dwc_visit_chemo_radiation c
LEFT JOIN public.clinic_master cm ON c.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.chemotherapy_radiation_master crm ON c.type_id = crm.id AND crm.is_active = TRUE
LEFT JOIN public.drug_regimen_master drm ON c.drug_regimen_id = drm.id AND drm.is_active = TRUE
LEFT JOIN public.route_master rm ON c.route_id = rm.id AND rm.is_active = TRUE
LEFT JOIN public.chemo_radiation_response_master resp ON c.response_id = resp.id AND resp.is_active = TRUE
WHERE c.is_active = TRUE

UNION ALL

SELECT
    c.patient_id,
    c.clinic_id,
    COALESCE(cm.clinic_name, 'RAC') AS clinic_name,
    'baseline'::text AS stage,
    crm.name AS chemo_radiation_type,
    drm.name AS drug_regimen_name,
    c.brand::text AS brand_name,
    c.cycle_no,
    c.day,
    c.start_date,
    c.end_date,
    c.strength::numeric AS strength,
    c.duration::numeric AS duration,
    rm.name AS route_name,
    resp.name AS response_name,
    c.remark
FROM rac.rac_baseline_chemotherapy_radiation c
LEFT JOIN public.clinic_master cm ON c.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.chemotherapy_radiation_master crm ON c.chemotherapy_radiation_id = crm.id AND crm.is_active = TRUE
LEFT JOIN public.drug_regimen_master drm ON c.drug_regimen_id = drm.id AND drm.is_active = TRUE
LEFT JOIN public.route_master rm ON c.route_id = rm.id AND rm.is_active = TRUE
LEFT JOIN public.chemo_radiation_response_master resp ON c.response_id = resp.id AND resp.is_active = TRUE
WHERE c.is_active = TRUE

UNION ALL

SELECT
    c.patient_id,
    c.clinic_id,
    COALESCE(cm.clinic_name, 'RAC') AS clinic_name,
    'visit'::text AS stage,
    crm.name AS chemo_radiation_type,
    drm.name AS drug_regimen_name,
    c.brand::text AS brand_name,
    c.cycle_no,
    c.day,
    c.start_date,
    c.end_date,
    c.strength::numeric AS strength,
    c.duration::numeric AS duration,
    rm.name AS route_name,
    resp.name AS response_name,
    c.remark
FROM rac.rac_visit_chemotherapy_radiation c
LEFT JOIN public.clinic_master cm ON c.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.chemotherapy_radiation_master crm ON c.chemotherapy_radiation_id = crm.id AND crm.is_active = TRUE
LEFT JOIN public.drug_regimen_master drm ON c.drug_regimen_id = drm.id AND drm.is_active = TRUE
LEFT JOIN public.route_master rm ON c.route_id = rm.id AND rm.is_active = TRUE
LEFT JOIN public.chemo_radiation_response_master resp ON c.response_id = resp.id AND resp.is_active = TRUE
WHERE c.is_active = TRUE;
