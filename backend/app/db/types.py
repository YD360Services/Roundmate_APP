"""
Column types for LLD #2 / #12 (migration 0012).

UTCDateTime: stored as `timestamptz` on PostgreSQL, so every timestamp carries its zone in the database.
Python keeps seeing naive UTC datetimes (the code base uses `datetime.utcnow()` throughout), so this
change needs no edits at the call sites:
- write: naive values are taken as UTC; aware values are converted to UTC
- read: values come back as naive UTC

UUIDStr: stored as native `uuid` on PostgreSQL (and CHAR(36) elsewhere), but Python reads and writes
plain strings, as before. A value that is not a UUID raises on write instead of being stored, so a
malformed ID can't slip in where a foreign key is expected.
"""
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import CHAR, DateTime
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.types import TypeDecorator


class UTCDateTime(TypeDecorator):
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], dialect) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        if dialect.name != "postgresql":
            return value.replace(tzinfo=None)  # SQLite has no zone support: store naive UTC
        return value

    def process_result_value(self, value: Optional[datetime], dialect) -> Optional[datetime]:
        if value is None or value.tzinfo is None:
            return value
        return value.astimezone(timezone.utc).replace(tzinfo=None)


class UUIDStr(TypeDecorator):
    impl = CHAR(36)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(PG_UUID(as_uuid=False))
        return dialect.type_descriptor(CHAR(36))

    def process_bind_param(self, value: Any, dialect) -> Optional[str]:
        if value is None:
            return None
        return str(uuid.UUID(str(value)))  # ValueError for anything that is not a UUID

    def process_result_value(self, value: Any, dialect) -> Optional[str]:
        return None if value is None else str(value)
