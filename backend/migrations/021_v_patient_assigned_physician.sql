-- Assigned doctor per patient, with the doctor's name only. user_master holds credentials,
-- so the chatbot reads doctor names through this view instead of that table.
CREATE OR REPLACE VIEW public.v_patient_assigned_physician AS
SELECT
    pap.patient_id,
    pap.physician_id,
    TRIM(CONCAT_WS(' ', um.first_name, um.last_name)) AS physician_name,
    pap.from_date,
    pap.to_date,
    pap.is_active
FROM public.patient_assigned_physician_master pap
LEFT JOIN public.user_master um ON um.id = pap.physician_id;

GRANT SELECT ON public.v_patient_assigned_physician TO chatbot_readonly;
