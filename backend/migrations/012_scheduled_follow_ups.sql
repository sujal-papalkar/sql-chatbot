-- A schedule row represents a proposed follow-up associated with a recorded visit.
CREATE OR REPLACE VIEW public.v_scheduled_follow_up AS
SELECT
    s.schedule_source,
    s.schedule_id,
    s.patient_id,
    s.clinic_id,
    c.clinic_name,
    s.visit_id,
    s.scheduled_date
FROM (
    SELECT 'DWC'::text AS schedule_source, id AS schedule_id, patient_id, clinic_id,
           visit_id, next_follow_up_date AS scheduled_date
    FROM dwc.dwc_visit_next_follow_up
    WHERE is_active IS TRUE AND next_follow_up_date IS NOT NULL
    UNION ALL
    SELECT 'RAC'::text, id, patient_id, clinic_id, visit_id, next_follow_up_date
    FROM rac.rac_visit_next_follow_up
    WHERE is_active IS TRUE AND next_follow_up_date IS NOT NULL
) s
LEFT JOIN public.clinic_master c ON c.id = s.clinic_id;

COMMENT ON VIEW public.v_scheduled_follow_up IS
    'One row per active dated schedule record. Uses the scheduled follow-up date and is separate from recorded visits.';

GRANT SELECT ON public.v_scheduled_follow_up TO chatbot_readonly;
