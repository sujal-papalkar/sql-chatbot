-- 010_v_diagnosis_ayurvedic_cols.sql
-- Expose all Ayurvedic diagnosis clinical columns on v_diagnosis_all.

DROP VIEW IF EXISTS public.v_diagnosis_all CASCADE;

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
    NULL::text AS avayava_drushti_name,
    NULL::text AS srotas_drushti_name,
    NULL::text AS dhatu_drushti_name,
    NULL::text AS upadhatu_drushti_name,
    NULL::text AS mala_drushti_name,
    NULL::text AS agni_vikriti_name,
    NULL::text AS oja_vikriti_name,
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
    NULL::text AS avayava_drushti_name,
    NULL::text AS srotas_drushti_name,
    NULL::text AS dhatu_drushti_name,
    NULL::text AS upadhatu_drushti_name,
    NULL::text AS mala_drushti_name,
    NULL::text AS agni_vikriti_name,
    NULL::text AS oja_vikriti_name,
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
    NULL::text AS avayava_drushti_name,
    NULL::text AS srotas_drushti_name,
    NULL::text AS dhatu_drushti_name,
    NULL::text AS upadhatu_drushti_name,
    NULL::text AS mala_drushti_name,
    NULL::text AS agni_vikriti_name,
    NULL::text AS oja_vikriti_name,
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
    NULL::text AS avayava_drushti_name,
    NULL::text AS srotas_drushti_name,
    NULL::text AS dhatu_drushti_name,
    NULL::text AS upadhatu_drushti_name,
    NULL::text AS mala_drushti_name,
    NULL::text AS agni_vikriti_name,
    NULL::text AS oja_vikriti_name,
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
    adm.name AS avayava_drushti_name,
    sdm.name AS srotas_drushti_name,
    dhdm.name AS dhatu_drushti_name,
    udm.name AS upadhatu_drushti_name,
    mdm.name AS mala_drushti_name,
    agm.name AS agni_vikriti_name,
    ovm.name AS oja_vikriti_name,
    NULL::integer AS diagnosis_year,
    d.created_on::date AS record_date,
    d.remark AS remarks
FROM dwc.dwc_baseline_ayurvedic_diagnosis d
LEFT JOIN public.clinic_master cm ON d.clinic_id = cm.id AND cm.is_active = TRUE
LEFT JOIN public.ayurvedic_nidan_master anm ON d.ayurvedic_nidan_id = anm.id AND anm.is_active = TRUE
LEFT JOIN public.avastha_master avm ON d.avastha_id = avm.id AND avm.is_active = TRUE
LEFT JOIN public.dosha_drushti_master ddm ON d.dosh_drushti_id = ddm.id AND ddm.is_active = TRUE
LEFT JOIN public.avayava_drushti_master adm ON d.avayava_drushti_id = adm.id AND adm.is_active = TRUE
LEFT JOIN public.srotas_drushti_master sdm ON d.srotas_drushti_id = sdm.id AND sdm.is_active = TRUE
LEFT JOIN public.dhatu_drushti_master dhdm ON d.dhatu_drushti_id = dhdm.id AND dhdm.is_active = TRUE
LEFT JOIN public.upadhatu_drushti_master udm ON d.upadhatu_drushti_id = udm.id AND udm.is_active = TRUE
LEFT JOIN public.mala_drushti_master mdm ON d.mala_drushti_id = mdm.id AND mdm.is_active = TRUE
LEFT JOIN public.agni_vikriti_master agm ON d.agni_vikriti_id = agm.id AND agm.is_active = TRUE
LEFT JOIN public.oja_vikriti_master ovm ON d.oja_vikriti_id = ovm.id AND ovm.is_active = TRUE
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
    adm.avayava_drushti_name,
    sdm.srotas_drushti_name,
    dhdm.dhatu_drushti_name,
    udm.upadhatu_drushti_name,
    mdm.mala_drushti_name,
    agm.agni_vikriti_name,
    ovm.oja_vikriti_name,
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
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS avayava_drushti_name
    FROM public.avayava_drushti_master x WHERE x.id = ANY(d.avayava_drushti_id) AND x.is_active = TRUE
) adm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS srotas_drushti_name
    FROM public.srotas_drushti_master x WHERE x.id = ANY(d.srotas_drushti_id) AND x.is_active = TRUE
) sdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS dhatu_drushti_name
    FROM public.dhatu_drushti_master x WHERE x.id = ANY(d.dhatu_drushti_id) AND x.is_active = TRUE
) dhdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS upadhatu_drushti_name
    FROM public.upadhatu_drushti_master x WHERE x.id = ANY(d.upadhatu_drushti_id) AND x.is_active = TRUE
) udm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS mala_drushti_name
    FROM public.mala_drushti_master x WHERE x.id = ANY(d.mala_drushti_id) AND x.is_active = TRUE
) mdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS agni_vikriti_name
    FROM public.agni_vikriti_master x WHERE x.id = ANY(d.agni_vikriti_id) AND x.is_active = TRUE
) agm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS oja_vikriti_name
    FROM public.oja_vikriti_master x WHERE x.id = ANY(d.oja_vikriti_id) AND x.is_active = TRUE
) ovm ON TRUE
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
    adm.avayava_drushti_name,
    sdm.srotas_drushti_name,
    dhdm.dhatu_drushti_name,
    udm.upadhatu_drushti_name,
    mdm.mala_drushti_name,
    agm.agni_vikriti_name,
    ovm.oja_vikriti_name,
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
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS avayava_drushti_name
    FROM public.avayava_drushti_master x WHERE x.id = ANY(d.avayava_drushti_id) AND x.is_active = TRUE
) adm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS srotas_drushti_name
    FROM public.srotas_drushti_master x WHERE x.id = ANY(d.srotas_drushti_id) AND x.is_active = TRUE
) sdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS dhatu_drushti_name
    FROM public.dhatu_drushti_master x WHERE x.id = ANY(d.dhatu_drushti_id) AND x.is_active = TRUE
) dhdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS upadhatu_drushti_name
    FROM public.upadhatu_drushti_master x WHERE x.id = ANY(d.upadhatu_drushti_id) AND x.is_active = TRUE
) udm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS mala_drushti_name
    FROM public.mala_drushti_master x WHERE x.id = ANY(d.mala_drushti_id) AND x.is_active = TRUE
) mdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS agni_vikriti_name
    FROM public.agni_vikriti_master x WHERE x.id = ANY(d.agni_vikriti_id) AND x.is_active = TRUE
) agm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS oja_vikriti_name
    FROM public.oja_vikriti_master x WHERE x.id = ANY(d.oja_vikriti_id) AND x.is_active = TRUE
) ovm ON TRUE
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
    adm.avayava_drushti_name,
    sdm.srotas_drushti_name,
    dhdm.dhatu_drushti_name,
    udm.upadhatu_drushti_name,
    mdm.mala_drushti_name,
    agm.agni_vikriti_name,
    ovm.oja_vikriti_name,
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
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS avayava_drushti_name
    FROM public.avayava_drushti_master x WHERE x.id = ANY(d.avayava_drushti_id) AND x.is_active = TRUE
) adm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS srotas_drushti_name
    FROM public.srotas_drushti_master x WHERE x.id = ANY(d.srotas_drushti_id) AND x.is_active = TRUE
) sdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS dhatu_drushti_name
    FROM public.dhatu_drushti_master x WHERE x.id = ANY(d.dhatu_drushti_id) AND x.is_active = TRUE
) dhdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS upadhatu_drushti_name
    FROM public.upadhatu_drushti_master x WHERE x.id = ANY(d.upadhatu_drushti_id) AND x.is_active = TRUE
) udm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS mala_drushti_name
    FROM public.mala_drushti_master x WHERE x.id = ANY(d.mala_drushti_id) AND x.is_active = TRUE
) mdm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS agni_vikriti_name
    FROM public.agni_vikriti_master x WHERE x.id = ANY(d.agni_vikriti_id) AND x.is_active = TRUE
) agm ON TRUE
LEFT JOIN LATERAL (
    SELECT STRING_AGG(DISTINCT x.name, ', ' ORDER BY x.name) AS oja_vikriti_name
    FROM public.oja_vikriti_master x WHERE x.id = ANY(d.oja_vikriti_id) AND x.is_active = TRUE
) ovm ON TRUE
WHERE d.is_active = TRUE;
