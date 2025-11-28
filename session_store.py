import os
import time
import certifi
from typing import Optional, Dict, Any

from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

# Load environment from .env if present
load_dotenv()


MONGODB_URI = os.getenv("MONGODB_URI") or os.getenv("MONGO_URI") or ""
MONGO_DB_NAME = os.getenv("MONGO_DB_NAME", "appeal_generation")
SESSION_TTL_DAYS = int(os.getenv("SESSION_TTL_DAYS", "7"))


class SessionStore:
    def __init__(self) -> None:
        # Async client suitable for Cosmos/Mongo
        self.client = AsyncIOMotorClient(
            MONGODB_URI,
            tlsCAFile=certifi.where() if ("mongodb+srv://" in (MONGODB_URI or "") or ".cosmos.azure.com" in (MONGODB_URI or "")) else None,
        )
        self.db = self.client[MONGO_DB_NAME]
        self.sessions = self.db["sessions"]
        self.session_states = self.db["session_states"]

    async def ensure_indexes(self) -> None:
        ttl_seconds = max(1, SESSION_TTL_DAYS * 86400)
        try:
            await self.sessions.create_index("last_accessed_at", expireAfterSeconds=ttl_seconds)
        except Exception:
            pass
        try:
            await self.session_states.create_index("updated_at", expireAfterSeconds=ttl_seconds)
        except Exception:
            pass
        try:
            await self.session_states.create_index([("session_id", 1), ("claim_id", 1)], unique=True)
        except Exception:
            pass

    async def touch_session(self, session_id: str, last_claim_id: Optional[str] = None) -> None:
        now = int(time.time())
        update: Dict[str, Any] = {"last_accessed_at": now}
        if last_claim_id:
            update["last_claim_id"] = last_claim_id
        await self.sessions.update_one({"_id": session_id}, {"$set": update, "$setOnInsert": {"created_at": now}}, upsert=True)

    async def get_state(self, session_id: str, claim_id: str) -> Dict[str, Any]:
        doc = await self.session_states.find_one({"session_id": session_id, "claim_id": claim_id})
        return doc or {}

    async def upsert_state(self, session_id: str, claim_id: str, update: Dict[str, Any]) -> None:
        """Patch/merge update: only updates provided fields, preserves existing nested data."""
        if not update:
            return
        # Build $set with dot notation for nested fields to merge safely
        set_dict: Dict[str, Any] = {"updated_at": int(time.time())}
        for key, value in update.items():
            if isinstance(value, dict) and key in ("fields", "ai_checks"):
                # For nested dicts (fields, ai_checks), use dot notation to merge individual keys
                # This prevents overwriting the entire nested object
                for nested_key, nested_value in value.items():
                    set_dict[f"{key}.{nested_key}"] = nested_value
            else:
                # For top-level fields (phases, letter, template_path, etc.), set directly
                set_dict[key] = value
        
        await self.session_states.update_one(
            {"session_id": session_id, "claim_id": claim_id},
            {"$set": set_dict, "$setOnInsert": {"_id": f"{session_id}:{claim_id}", "session_id": session_id, "claim_id": claim_id}},
            upsert=True,
        )


store = SessionStore()


