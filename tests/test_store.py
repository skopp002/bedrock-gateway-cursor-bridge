import asyncio
import time

import pytest
from cryptography.fernet import Fernet

from app.store import DynamoDbStore, MemoryStore, TokenCipher


class FakeTable:
    """Just enough of a boto3 DynamoDB Table for DynamoDbStore."""

    def __init__(self):
        self.items = {}

    def get_item(self, Key, ConsistentRead):
        item = self.items.get(Key["pk"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item):
        self.items[Item["pk"]] = dict(Item)

    def delete_item(self, Key, ReturnValues=None):
        old = self.items.pop(Key["pk"], None)
        return {"Attributes": old} if old and ReturnValues == "ALL_OLD" else {}


def dynamodb_store():
    store = DynamoDbStore.__new__(DynamoDbStore)
    store._table = FakeTable()
    return store


@pytest.mark.parametrize("make", [MemoryStore, dynamodb_store])
def test_store_roundtrip_and_expiry(make):
    async def scenario():
        store = make()
        await store.put_session("a", {"x": 1}, time.time() + 60)
        await store.put_session("old", {"x": 2}, time.time() - 1)
        assert await store.get_session("a") == {"x": 1}
        assert await store.get_session("old") is None
        await store.delete_session("a")
        assert await store.get_session("a") is None

        await store.put_pending("s", {"verifier": "v"}, 60)
        assert await store.pop_pending("s") == {"verifier": "v"}
        assert await store.pop_pending("s") is None  # single use

    asyncio.run(scenario())


def test_cipher_supports_key_rotation():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    sealed = TokenCipher([old]).encrypt("refresh-token")
    assert TokenCipher([new, old]).decrypt(sealed) == "refresh-token"
    with pytest.raises(ValueError):
        TokenCipher([new]).decrypt(sealed)


def test_cipher_accepts_secrets_manager_generated_key():
    """CloudFormation generates a 43-char alphanumeric key (no '=' padding)."""
    import secrets
    import string

    key = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(43))
    cipher = TokenCipher([key])
    assert cipher.decrypt(cipher.encrypt("rt")) == "rt"
