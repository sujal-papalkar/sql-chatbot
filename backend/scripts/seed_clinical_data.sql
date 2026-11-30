-- Realistic Clinical Seed Data for Rasayu Chatbot Evaluation (idempotent)
-- Covers both RAC (clinic_id=1, patients 1..10) and DWC (clinic_id=2, patients 11..20).

-- 1. Seed a side effect master row for array-FK (= ANY) testing
INSERT INTO public.medicine_side_effect_master (id, hospital_id, clinic_id, name, is_active)
VALUES (1, 1, 2, 'Mild Nausea', TRUE)
ON CONFLICT (id) DO NOTHING;

-- 2. Multiple addresses & contacts for patient 1 & 12 (tests fan-out safety)
INSERT INTO public.patient_address_master (id, patient_id, address_type, address_line_1, city, state, country, postal_code, is_primary, is_active)
VALUES
  (21, 1, 'Secondary', 'FC Road', 'Pune', 'Maharashtra', 'India', '411004', FALSE, TRUE),
  (22, 12, 'Secondary', 'Kothrud', 'Pune', 'Maharashtra', 'India', '411038', FALSE, TRUE)
ON CONFLICT (id) DO NOTHING;

INSERT INTO public.patient_contact_master (id, patient_id, contact_person, phone_type, phone_number, for_communication, is_active)
VALUES
  (21, 1, 'Spouse', 'Secondary', '9822001122', FALSE, TRUE),
  (22, 12, 'Parent', 'Secondary', '9822003344', FALSE, TRUE)
ON CONFLICT (id) DO NOTHING;

-- 3. DWC & RAC Comorbidities (Diabetes=2, Hypertension=1, CKD=8; plus 1 inactive row)
INSERT INTO dwc.dwc_baseline_comorbidities (id, hospital_id, clinic_id, patient_id, comorbidity_id, year_of_diagnosis, duration_at_baseline, comment, is_active)
VALUES
  (1, 1, 2, 11, 2, 2021, '5 years', 'Controlled on oral hypoglycemics', TRUE),
  (2, 1, 2, 12, 1, 2020, '6 years', 'Essential Hypertension', TRUE),
  (3, 1, 2, 12, 2, 2022, '4 years', 'Type 2 Diabetes Mellitus', TRUE),
  (4, 1, 2, 13, 8, 2023, '3 years', 'Stage 3 CKD', TRUE),
  (5, 1, 2, 14, 2, 2019, '7 years', 'Historical inactive record', FALSE)
ON CONFLICT (id) DO NOTHING;

INSERT INTO rac.rac_baseline_comorbidities (id, hospital_id, clinic_id, patient_id, comorbidity_id, year_of_diagnosis, duration_at_baseline, comment, is_active)
VALUES
  (1, 1, 1, 1, 2, 2020, '6 years', 'Diabetes alongside oncology care', TRUE),
  (2, 1, 1, 2, 1, 2018, '8 years', 'Hypertension', TRUE),
  (3, 1, 1, 4, 8, 2024, '2 years', 'Renal monitoring required', TRUE)
ON CONFLICT (id) DO NOTHING;

-- 4. DWC Current Medications (multiple meds per patient, array side_effect_id, plus 1 inactive row)
INSERT INTO dwc.dwc_baseline_current_medication (id, hospital_id, clinic_id, patient_id, pathy_type, form_id, brand_id, generic_id, strength, strength_unit_id, frequency_id, duration, duration_unit_id, side_effect_id, remark, is_active)
VALUES
  (1, 1, 2, 11, 'Allopathy', 1, NULL, 1, '500', 1, 12, '6', 3, ARRAY[1], 'Metformin 500mg BD after meals', TRUE),
  (2, 1, 2, 12, 'Allopathy', 1, NULL, 2, '40', 1, 11, '12', 3, NULL, 'Telmisartan 40mg OD', TRUE),
  (3, 1, 2, 12, 'Allopathy', 1, NULL, 1, '500', 1, 12, '12', 3, ARRAY[1], 'Metformin 500mg BD', TRUE),
  (4, 1, 2, 13, 'Ayurveda', 1, 3, NULL, '250', 1, 12, '3', 3, NULL, 'Ashwagandha tablet', TRUE),
  (5, 1, 2, 14, 'Allopathy', 1, NULL, 3, '5', 1, 11, '1', 3, NULL, 'Stopped medication', FALSE)
ON CONFLICT (id) DO NOTHING;

-- 5. RAC Allopathy Diagnoses (so v_diagnosis_all spans both RAC & DWC)
INSERT INTO rac.rac_baseline_allopathy_diagnosis (id, hospital_id, clinic_id, patient_id, disease_group_id, disease_type_id, disease_stage_id, disease_grading_id, diagnosis_year, date_of_diagnosis, remark, is_active)
VALUES
  (1, 1, 1, 1, 1, 1, NULL, NULL, 2025, '2025-06-15', 'Carcinoma Breast baseline', TRUE),
  (2, 1, 1, 2, 1, 2, NULL, NULL, 2025, '2025-08-20', 'Carcinoma Colon baseline', TRUE),
  (3, 1, 1, 4, 1, 3, NULL, NULL, 2026, '2026-01-10', 'Carcinoma Lung baseline', TRUE)
ON CONFLICT (id) DO NOTHING;

-- 6. DWC & RAC Ayurvedic Diagnoses
INSERT INTO dwc.dwc_baseline_ayurvedic_diagnosis (id, hospital_id, clinic_id, patient_id, avastha_id, dosh_drushti_id, remark, is_active)
VALUES
  (1, 1, 2, 11, 1, 9, 'Vata predominant Prameha', TRUE),
  (2, 1, 2, 12, 1, 10, 'Pitta predominant Raktapitta', TRUE)
ON CONFLICT (id) DO NOTHING;

INSERT INTO rac.rac_baseline_ayurvedic_diagnosis (id, hospital_id, clinic_id, patient_id, avastha_id, dosha_drushti_id, remark, is_active)
VALUES
  (1, 1, 1, 1, ARRAY[1], ARRAY[9, 11], 'Vata-Kapha Arbuda assessment', TRUE)
ON CONFLICT (id) DO NOTHING;

-- 7. Additional RAC visits (spread across months + 1 inactive visit)
INSERT INTO rac.rac_visit_master (id, hospital_id, clinic_id, patient_id, visit_no, visit_date, visit_type, is_active)
VALUES
  (5, 1, 1, 1, 1, '2026-09-15', 'Follow-Up', TRUE),
  (6, 1, 1, 2, 1, '2026-07-10', 'Cancelled', FALSE)
ON CONFLICT (id) DO NOTHING;
