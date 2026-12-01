-- DWC headers extend visit-master records via visit_id. Reporting uses the master
-- primary key, clinical date, clinic, and recorded visit type for both clinics.
-- Existing v_latest_visit consumes v_visit_all and inherits this grain.

CREATE OR REPLACE VIEW public.v_visit_all AS
SELECT
    v.patient_id,
    v.clinic_id,
    c.clinic_name::varchar AS clinic_name,
    v.id AS visit_id,
    v.visit_no,
    v.visit_date,
    v.visit_type::text AS visit_type,
    m.name AS mode_of_consultation
FROM rac.rac_visit_master v
LEFT JOIN public.clinic_master c ON c.id = v.clinic_id
LEFT JOIN public.visit_mode_master m ON m.id = v.mode_of_consultation_id
WHERE v.is_active = TRUE;

