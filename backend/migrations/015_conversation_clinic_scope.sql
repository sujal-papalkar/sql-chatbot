ALTER TABLE chatbot.conversations
    ADD COLUMN IF NOT EXISTS authorized_clinic_ids integer[];
