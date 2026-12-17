from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ChatMessage:
    role: str
    text: str
    timestamp: datetime | None = None
    sender: str | None = None


@dataclass(frozen=True)
class Conversation:
    external_id: str
    title: str
    source_app: str
    occurred_at: datetime
    messages: list[ChatMessage] = field(default_factory=list)
    source_path: Path | None = None
    register: str = "operativo"

    def render_text(self) -> str:
        header = f"[{self.source_app}] {self.title} ({self.occurred_at:%Y-%m-%d %H:%M})"
        lines = [header]
        for msg in self.messages:
            speaker = msg.sender or msg.role
            lines.append(f"{speaker}: {msg.text}")
        return "\n".join(lines)

    def content_hash(self) -> str:
        raw = f"{self.source_app}:{self.external_id}:{self.render_text()}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def to_metadata(self) -> dict[str, Any]:
        return {
            "external_id": self.external_id,
            "title": self.title,
            "source_app": self.source_app,
            "register": self.register,
            "message_count": len(self.messages),
            "source_file": self.source_path.name if self.source_path else None,
        }


def ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)
