// Default pre-generated tokens for quick 1-click role switching in development
export const ROLE_TOKENS = {
  doctor: {
    role: "doctor",
    label: "Doctor",
    subtitle: "Clinical, diagnosis, and medical history access",
    badgeColor: "#0d9488", // teal
    token: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6MSwibmFtZSI6IkRyLiBTdWphbCIsInJvbGUiOiJkb2N0b3IiLCJleHAiOjE4MjY5NjU3ODMsImlhdCI6MTc5NTQyOTc4M30.y6iN3SBhVnZ9xlimxkXiYPXIMXBuALRumS0CSViyJG0",
    name: "Dr. Sujal",
  },
  clinic_admin: {
    role: "clinic_admin",
    label: "Clinic Admin",
    subtitle: "Operations, appointments, and patient flow",
    badgeColor: "#3b82f6", // blue
    token: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6MSwibmFtZSI6IkNsaW5pYyBNYW5hZ2VyIiwicm9sZSI6ImNsaW5pY19hZG1pbiIsImV4cCI6MTgyNjk2NTc4MywiaWF0IjoxNzk1NDI5NzgzfQ.M0HF13oRZdZyA8eNT9gBshwpQG0aWhpv-U3UbThwuSg",
    name: "Clinic Manager",
  },
  admin: {
    role: "admin",
    label: "System Admin",
    subtitle: "Full unrestricted access across all 474 tables",
    badgeColor: "#8b5cf6", // purple
    token: "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6MSwibmFtZSI6IkFkbWluIFVzZXIiLCJyb2xlIjoiYWRtaW4iLCJleHAiOjE4MjY5NjU3ODMsImlhdCI6MTc5NTQyOTc4M30.Q8d9rbKppjWy-cxwziovfJ-TENwpHH-8wMQolCouzSU",
    name: "Admin User",
  },
};

export const QUICK_PROMPTS = [
  {
    title: "Patient Counts",
    prompt: "How many patients are in the database?",
    category: "Overview",
  },
  {
    title: "Allopathy Diagnoses",
    prompt: "Show baseline allopathy diagnosis records",
    category: "Clinical",
  },
  {
    title: "Chemo & Radiation",
    prompt: "Show baseline chemotherapy and radiation history",
    category: "Oncology",
  },
  {
    title: "Patient Diet Habits",
    prompt: "Show patient diet habit records",
    category: "Diet & Lifestyle",
  },
  {
    title: "Ayurvedic Diagnoses",
    prompt: "Show baseline ayurvedic diagnosis records",
    category: "Ayurveda",
  },
  {
    title: "Family Medical History",
    prompt: "Show baseline family history records",
    category: "History",
  },
];
