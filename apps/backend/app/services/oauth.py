from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from typing import Any

from app.core.config import Settings
from app.db.mongodb import MongoDatabase
from app.domain.common import utc_now

OAUTH_STATE_COOKIE = "line_oauth_state"
OAUTH_STATE_COOKIE_PATH = "/api/v1/auth/line"


class OAuthStateService:
    def __init__(self, db: MongoDatabase, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    @staticmethod
    def _hash(state: str) -> str:
        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    async def store(
        self,
        *,
        state: str,
        nonce: str,
        origin: str,
        chat_user_id: str | None,
    ) -> None:
        now = utc_now()
        await self.db.oauth_states.insert_one(
            {
                "stateHash": self._hash(state),
                "nonce": nonce,
                "origin": origin,
                "chatUserId": chat_user_id,
                "createdAt": now,
                "expiresAt": now + timedelta(minutes=self.settings.oauth_state_ttl_minutes),
            }
        )

    async def consume(self, state: str) -> dict[str, Any] | None:
        return await self.db.oauth_states.find_one_and_delete(
            {"stateHash": self._hash(state), "expiresAt": {"$gt": utc_now()}},
            sort=[("createdAt", 1)],
        )


def oauth_state_cookie_value(state: str) -> str:
    """Return the cookie value that binds an OAuth state to one browser."""

    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def oauth_state_cookie_matches(cookie_value: str | None, state: str) -> bool:
    """True when the callback state was issued to this browser."""

    if not cookie_value:
        return False
    expected = oauth_state_cookie_value(state)
    if len(cookie_value) != len(expected):
        return False
    return secrets.compare_digest(cookie_value, expected)
