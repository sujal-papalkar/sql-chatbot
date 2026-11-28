"""
Helper script to generate a signed JWT token for testing and frontend integration.
Reads JWT_SECRET from .env automatically.
"""
import argparse
import datetime
import jwt
from pathlib import Path
from dotenv import dotenv_values

env_path = Path(__file__).parent / ".env"
config = dotenv_values(env_path)

JWT_SECRET = config.get("JWT_SECRET", "rasayu-clinic-secret-2026")
JWT_ALGORITHM = config.get("JWT_ALGORITHM", "HS256")

def generate_token(user_id=1, name="Sujal Papalkar", role="admin", days=365):
    payload = {
        "id": user_id,
        "name": name,
        "role": role,
        "exp": datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days),
        "iat": datetime.datetime.now(datetime.timezone.utc),
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    return token

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate a JWT token for Rasayu Clinic Chatbot")
    parser.add_argument("--id", type=int, default=1, help="User ID (default: 1)")
    parser.add_argument("--name", type=str, default="Sujal Papalkar", help="User Name (default: Sujal Papalkar)")
    parser.add_argument("--role", type=str, default="admin", help="Role (allowed: admin, clinic_admin, doctor)")
    parser.add_argument("--days", type=int, default=365, help="Validity in days (default: 365)")

    args = parser.parse_args()
    token = generate_token(user_id=args.id, name=args.name, role=args.role, days=args.days)

    print("\n" + "=" * 60)
    print("RASAYU CLINIC JWT TOKEN GENERATOR")
    print("=" * 60)
    print(f"User ID   : {args.id}")
    print(f"User Name : {args.name}")
    print(f"Role      : {args.role}")
    print(f"Valid For : {args.days} days")
    print(f"Secret Key: {JWT_SECRET}")
    print("-" * 60)
    print("Token:")
    print(token)
    print("=" * 60)
    print("\nHow to use in Swagger UI (http://localhost:8000/docs):")
    print("Click 'Authorize' and enter:")
    print(f"Bearer {token}")
    print("\nHow to use in cURL / Postman Header:")
    print(f"Authorization: Bearer {token}\n")
