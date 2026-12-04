-- patient_master holds a marital_status_id that matches no marital_status_master row,
-- so fall back to the baseline personal medical details. No patient data changes.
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
    COALESCE(msm.name, (
        SELECT x.name
        FROM (
            SELECT patient_id, marital_status_id, is_active FROM dwc.dwc_baseline_personal_medical_details
            UNION ALL
            SELECT patient_id, marital_status_id, is_active FROM rac.rac_baseline_personal_medical_details
        ) b
        JOIN public.marital_status_master x ON x.id = b.marital_status_id AND x.is_active = TRUE
        WHERE b.patient_id = pm.id AND b.is_active = TRUE
        LIMIT 1
    )) AS marital_status,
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

GRANT SELECT ON public.v_patient_summary TO chatbot_readonly;
