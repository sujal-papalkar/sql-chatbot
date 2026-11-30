import uuid
import pytest

from app.pii.guard import PIITokenizer
from app.pii.vault import PIIVaultStore
from scripts.run_migrations import run_migrations


def test_fernet_roundtrip_and_token_stability():
    store = PIIVaultStore(key_override="test-secret-key-for-vault")
    tok1 = PIITokenizer(known_names={"suresh", "patil", "ananya", "deshpande"})
    masked1 = tok1.tokenize_text("Show diagnosis of Suresh Patil")
    assert "<PERSON_1>" in masked1

    encrypted = store.encrypt_state(tok1.export_state())
    assert b"Suresh" not in encrypted

    tok2 = PIITokenizer(known_names={"suresh", "patil", "ananya", "deshpande"})
    tok2.load_state(store.decrypt_state(encrypted))
    masked2 = tok2.tokenize_text("Show medications of Suresh Patil and Ananya Deshpande")
    assert "<PERSON_1>" in masked2
    assert "<PERSON_2>" in masked2
    assert tok2.detokenize_text("<PERSON_1>") == "Suresh Patil"


@pytest.mark.asyncio
async def test_postgres_vault_isolated_per_conversation():
    await run_migrations()
    from app.conversation.repo import ConversationRepo

    repo = ConversationRepo()
    store = PIIVaultStore()
    c1 = uuid.uuid4()
    c2 = uuid.uuid4()
    await repo.get_or_create_conversation(conversation_id=c1, user_id="u1", role="doctor")
    await repo.get_or_create_conversation(conversation_id=c2, user_id="u1", role="doctor")

    try:
        t1 = await store.load_tokenizer(c1, known_names={"anil", "joshi"})
        assert t1.tokenize_text("Anil Joshi") == "<PERSON_1>"
        await store.save_tokenizer(c1, t1)

        # Reload same conversation -> <PERSON_1> is Anil Joshi
        t1_reloaded = await store.load_tokenizer(c1, known_names={"anil", "joshi"})
        assert t1_reloaded.tokenize_text("Show visits for Anil Joshi") == "Show visits for <PERSON_1>"

        # Different conversation -> empty vault
        t2 = await store.load_tokenizer(c2, known_names={"anil", "joshi", "shobha", "more"})
        assert t2.tokenize_text("Shobha More") == "<PERSON_1>"
        assert t2.detokenize_text("<PERSON_1>") == "Shobha More"
    finally:
        await repo.delete_conversation(c1, "u1")
        await repo.delete_conversation(c2, "u1")
