"""
Encrypted, Postgres-persisted per-conversation PII vault (Fernet, 24h TTL).
"""
from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.fernet import Fernet

from app.core.config import settings
from app.core.db import get_pool
from app.pii.guard import PIITokenizer


def _build_fernet(key_override: str | None = None) -> Fernet:
    raw_key = (key_override if key_override is not None else settings.pii_vault_key).strip()
    if raw_key:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except Exception:
            digest = hashlib.sha256(raw_key.encode("utf-8")).digest()
            return Fernet(base64.urlsafe_b64encode(digest))
    # Dev fallback derived from jwt_secret; prod should set PII_VAULT_KEY explicitly
    digest = hashlib.sha256(f"pii-vault:{settings.jwt_secret}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


class PIIVaultStore:
    def __init__(self, ttl_hours: int = 24, key_override: str | None = None):
        self._ttl_hours = ttl_hours
        self._fernet = _build_fernet(key_override)

    def encrypt_state(self, state: dict[str, Any]) -> bytes:
        raw = json.dumps(state, ensure_ascii=False).encode("utf-8")
        return self._fernet.encrypt(raw)

    def decrypt_state(self, payload: bytes) -> dict[str, Any]:
        raw = self._fernet.decrypt(payload)
        return json.loads(raw.decode("utf-8"))

    async def load_tokenizer(
        self,
        conversation_id: uuid.UUID,
        known_names: set[str] | None = None,
        extra_non_name_words: set[str] | None = None,
    ) -> PIITokenizer:
        tok = PIITokenizer(known_names=known_names, extra_non_name_words=extra_non_name_words)
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT payload, expires_at
                FROM chatbot.pii_vault
                WHERE conversation_id = $1 AND expires_at > now();
                """,
                conversation_id,
            )
        if row and row["payload"]:
            try:
                tok.load_state(self.decrypt_state(bytes(row["payload"])))
            except Exception:
                pass
        return tok

    async def save_tokenizer(self, conversation_id: uuid.UUID, tokenizer: PIITokenizer, *, connection=None) -> None:
        if connection is None:
            pool = await get_pool()
            async with pool.acquire() as conn:
                await self.save_tokenizer(conversation_id, tokenizer, connection=conn)
            return
        encrypted = self.encrypt_state(tokenizer.export_state())
        expires_at = datetime.now(timezone.utc) + timedelta(hours=self._ttl_hours)
        await connection.execute(
            """
            INSERT INTO chatbot.pii_vault (conversation_id, payload, expires_at)
            VALUES ($1, $2, $3)
            ON CONFLICT (conversation_id)
            DO UPDATE SET payload = EXCLUDED.payload, expires_at = EXCLUDED.expires_at;
            """,
            conversation_id,
            encrypted,
            expires_at,
        )

    async def delete_vault(self, conversation_id: uuid.UUID) -> None:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute("DELETE FROM chatbot.pii_vault WHERE conversation_id = $1;", conversation_id)
