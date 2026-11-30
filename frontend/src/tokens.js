// Role metadata for dev role-switching (tokens are minted at runtime via POST /api/dev/token when import.meta.env.DEV is true)
export const DEV_ROLES = {
  doctor: {
    role: "doctor",
    label: "Doctor",
    subtitle: "Clinical, diagnosis, and medical history access",
    badgeColor: "#0d9488", // teal
    name: "Dr. Sujal",
  },
};

export const QUICK_PROMPTS = [];
