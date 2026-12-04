"""
Helper script to generate a signed JWT token for testing and frontend integration.
Reads JWT_SECRET from .env automatically.
"""
import argparse
import datetime
import os
import sys
from pathlib import Path

import jwt

env_path = Path(__file__).parent / ".env"


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                values[key.strip()] = val.strip().strip('"').strip("'")
    return values


config = {**_read_env(env_path), **os.environ}
JWT_SECRET = config.get("JWT_SECRET", "")
JWT_ALGORITHM = config.get("JWT_ALGORITHM", "HS256")
if not JWT_SECRET:
    sys.exit("JWT_SECRET is not set in backend/.env or the environment.")


def generate_token(user_id=1, name="Sujal Papalkar", role="admin", days=1, clinic_ids=None):
    payload = {
        "id": user_id,
        "name": name,
        "role": role,
        "exp": datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=days),
        "iat": datetime.datetime.now(datetime.timezone.utc),
    }
    if clinic_ids:
        payload["allowed_clinic_ids"] = clinic_ids
    token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    return token

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate a JWT token for Rasayu Clinic Chatbot")
    parser.add_argument("--id", type=int, default=1, help="User ID (default: 1)")
    parser.add_argument("--name", type=str, default="Sujal Papalkar", help="User Name (default: Sujal Papalkar)")
    parser.add_argument("--role", type=str, default="admin", help="Role (allowed: admin, clinic_admin, doctor)")
    parser.add_argument("--days", type=int, default=1, help="Validity in days (default: 1)")
    parser.add_argument("--clinic", type=int, action="append", help="Allowed clinic id (repeatable)")

    args = parser.parse_args()
    token = generate_token(user_id=args.id, name=args.name, role=args.role, days=args.days, clinic_ids=args.clinic)

    print("\n" + "=" * 60)
    print("RASAYU CLINIC JWT TOKEN GENERATOR")
    print("=" * 60)
    print(f"User ID   : {args.id}")
    print(f"User Name : {args.name}")
    print(f"Role      : {args.role}")
    print(f"Valid For : {args.days} days")
    print("-" * 60)
    print("Token:")
    print(token)
    print("=" * 60)
    print("\nHow to use in Swagger UI (http://localhost:8000/docs):")
    print("Click 'Authorize' and enter:")
    print(f"Bearer {token}")
    print("\nHow to use in cURL / Postman Header:")
    print(f"Authorization: Bearer {token}\n")
