from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.ingest.parsers import ChatMessage, Conversation

# Android: 12/05/2024, 14:32 - Nombre: Mensaje
_ANDROID_RE = re.compile(
    r"^(\d{1,2}/\d{1,2}/\d{2,4}),\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?\s*m\.?)?)\s+-\s+([^:]+):\s*(.*)$",
    re.IGNORECASE,
)

# iOS: [12/05/24, 14:32:10] Nombre: Mensaje
_IOS_RE = re.compile(
    r"^\[(\d{1,2}/\d{1,2}/\d{2,4}),\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?\s*m\.?)?)\]\s+([^:]+):\s*(.*)$",
    re.IGNORECASE,
)

_SYSTEM_LINE_PATTERNS = (
    "<multimedia omitido>",
    "<media omitted>",
    "archivo adjunto",
    "los mensajes y las llamadas están cifrados de extremo a extremo",
    "messages and calls are end-to-end encrypted",
    "eliminaste este mensaje",
    "se eliminó este mensaje",
    "this message was deleted",
    "creó el grupo",
    "cambió el asunto",
    "cambió el ícono",
    "te añadió",
    "añadió a",
)

_REGISTER_BY_SUBDIR = {
    "karina": "karina",
    "social": "social",
    "notas": "operativo",
}

MAX_WINDOW_GAP = timedelta(hours=4)
MAX_WINDOW_MESSAGES = 60


def _parse_wa_datetime(date_str: str, time_str: str) -> datetime | None:
    norm_time = (
        time_str.lower()
        .replace("\u202f", " ")
        .replace("\xa0", " ")
        .replace("a. m.", "am")
        .replace("p. m.", "pm")
        .replace("a.m.", "am")
        .replace("p.m.", "pm")
        .strip()
    )
    for date_fmt in ("%d/%m/%Y", "%d/%m/%y"):
        for time_fmt in ("%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M:%S %p", "%I:%M%p", "%I:%M:%S%p"):
            try:
                dt = datetime.strptime(f"{date_str} {norm_time}", f"{date_fmt} {time_fmt}")
                return dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _is_system_noise(text: str) -> bool:
    lowered = text.strip().lower()
    if not lowered:
        return True
    return any(pat in lowered for pat in _SYSTEM_LINE_PATTERNS)


def detect_whatsapp_register(file_path: Path, whatsapp_root: Path) -> str:
    try:
        rel = file_path.relative_to(whatsapp_root)
        if len(rel.parts) >= 2:
            subdir = rel.parts[0].lower()
            return _REGISTER_BY_SUBDIR.get(subdir, "social")
    except ValueError:
        pass
    return "social"


def parse_whatsapp_file(
    file_path: Path, *, whatsapp_root: Path | None = None
) -> list[Conversation]:
    raw_lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
    register = (
        detect_whatsapp_register(file_path, whatsapp_root)
        if whatsapp_root
        else "social"
    )

    parsed_msgs: list[ChatMessage] = []
    current_dt: datetime | None = None
    current_sender: str | None = None
    current_lines: list[str] = []

    def _flush() -> None:
        if current_sender is None or not current_lines:
            return
        body = "\n".join(current_lines).strip()
        if _is_system_noise(body):
            return
        parsed_msgs.append(
            ChatMessage(
                role="user",
                text=body,
                timestamp=current_dt,
                sender=current_sender.strip(),
            )
        )

    for raw_line in raw_lines:
        line = raw_line.lstrip("\ufeff")
        match = _ANDROID_RE.match(line) or _IOS_RE.match(line)
        if match:
            _flush()
            date_s, time_s, sender, msg_text = match.groups()
            current_dt = _parse_wa_datetime(date_s, time_s)
            current_sender = sender.strip()
            current_lines = [msg_text]
        else:
            if current_sender is not None:
                current_lines.append(line)

    _flush()

    if not parsed_msgs:
        return []

    windows: list[list[ChatMessage]] = []
    current_win: list[ChatMessage] = []
    last_ts: datetime | None = None

    for msg in parsed_msgs:
        gap_exceeded = (
            last_ts is not None
            and msg.timestamp is not None
            and (msg.timestamp - last_ts) > MAX_WINDOW_GAP
        )
        size_exceeded = len(current_win) >= MAX_WINDOW_MESSAGES
        if current_win and (gap_exceeded or size_exceeded):
            windows.append(current_win)
            current_win = []
        current_win.append(msg)
        if msg.timestamp is not None:
            last_ts = msg.timestamp

    if current_win:
        windows.append(current_win)

    conversations: list[Conversation] = []
    for idx, win in enumerate(windows, start=1):
        occurred_at = win[0].timestamp or datetime.now(timezone.utc)
        conversations.append(
            Conversation(
                external_id=f"{file_path.stem}:w{idx:04d}",
                title=f"WhatsApp {file_path.stem} #{idx}",
                source_app="whatsapp",
                occurred_at=occurred_at,
                messages=win,
                source_path=file_path,
                register=register,
            )
        )
    return conversations


def load_whatsapp_chats(
    whatsapp_root: Path, *, subdir: str | None = None
) -> list[Conversation]:
    target_dir = whatsapp_root / subdir if subdir else whatsapp_root
    if not target_dir.exists():
        return []
    conversations: list[Conversation] = []
    for path in sorted(target_dir.rglob("*.txt")):
        if path.is_file():
            conversations.extend(
                parse_whatsapp_file(path, whatsapp_root=whatsapp_root)
            )
    return conversations
