from __future__ import annotations

import html as html_lib
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.ingest.parsers import ChatMessage, Conversation, ensure_utc


def _ts_from_epoch(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def _ts_from_iso(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip().replace("Z", "+00:00")
    try:
        return ensure_utc(datetime.fromisoformat(cleaned))
    except ValueError:
        return None


def _extract_chatgpt_text(message_obj: dict[str, Any]) -> str:
    content = message_obj.get("content") or {}
    if isinstance(content, str):
        return content.strip()
    parts = content.get("parts") or []
    texts: list[str] = []
    for part in parts:
        if isinstance(part, str) and part.strip():
            texts.append(part.strip())
        elif isinstance(part, dict) and isinstance(part.get("text"), str):
            texts.append(part["text"].strip())
    return "\n".join(texts).strip()


def _parse_chatgpt_conversation(
    conv: dict[str, Any], source_path: Path
) -> Conversation | None:
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict):
        return None

    ordered_nodes: list[dict[str, Any]] = []
    current_id = conv.get("current_node")
    if current_id and current_id in mapping:
        seen: set[str] = set()
        chain: list[dict[str, Any]] = []
        cursor = current_id
        while cursor and cursor in mapping and cursor not in seen:
            seen.add(cursor)
            node = mapping[cursor]
            chain.append(node)
            cursor = node.get("parent")
        chain.reverse()
        ordered_nodes = chain
    else:
        ordered_nodes = sorted(
            mapping.values(),
            key=lambda n: float((n.get("message") or {}).get("create_time") or 0.0),
        )

    messages: list[ChatMessage] = []
    for node in ordered_nodes:
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        author = (msg.get("author") or {}).get("role") or "unknown"
        if author == "system":
            continue
        text = _extract_chatgpt_text(msg)
        if not text:
            continue
        ts = _ts_from_epoch(msg.get("create_time"))
        messages.append(ChatMessage(role=author, text=text, timestamp=ts))

    if not messages:
        return None

    occurred_at = (
        _ts_from_epoch(conv.get("create_time"))
        or messages[0].timestamp
        or _ts_from_epoch(conv.get("update_time"))
        or datetime.now(timezone.utc)
    )
    return Conversation(
        external_id=str(conv.get("id") or conv.get("conversation_id") or source_path.name),
        title=str(conv.get("title") or "ChatGPT sin título").strip(),
        source_app="chatgpt",
        occurred_at=ensure_utc(occurred_at),
        messages=messages,
        source_path=source_path,
        register="operativo",
    )


def _parse_claude_conversation(
    conv: dict[str, Any], source_path: Path
) -> Conversation | None:
    raw_msgs = conv.get("chat_messages")
    if not isinstance(raw_msgs, list):
        return None

    messages: list[ChatMessage] = []
    for item in raw_msgs:
        if not isinstance(item, dict):
            continue
        sender = str(item.get("sender") or "unknown").lower()
        role = "user" if sender in {"human", "user"} else "assistant"
        text = str(item.get("text") or "").strip()
        if not text and isinstance(item.get("content"), list):
            parts = [
                str(p.get("text") or "").strip()
                for p in item["content"]
                if isinstance(p, dict) and p.get("text")
            ]
            text = "\n".join(p for p in parts if p)
        if not text:
            continue
        ts = _ts_from_iso(item.get("created_at") or item.get("updated_at"))
        messages.append(ChatMessage(role=role, text=text, timestamp=ts))

    if not messages:
        return None

    occurred_at = (
        _ts_from_iso(conv.get("created_at"))
        or messages[0].timestamp
        or datetime.now(timezone.utc)
    )
    return Conversation(
        external_id=str(conv.get("uuid") or conv.get("id") or source_path.name),
        title=str(conv.get("name") or conv.get("title") or "Claude sin título").strip(),
        source_app="claude",
        occurred_at=ensure_utc(occurred_at),
        messages=messages,
        source_path=source_path,
        register="operativo",
    )


def _parse_gemini_json(data: Any, source_path: Path) -> list[Conversation]:
    items = data if isinstance(data, list) else [data]
    convs: list[Conversation] = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        # Google Takeout My Activity format or generic Gemini JSON
        title = str(item.get("title") or item.get("header") or f"Gemini #{idx + 1}").strip()
        ts = _ts_from_iso(item.get("time") or item.get("create_time") or item.get("timestamp"))
        prompt = str(item.get("prompt") or item.get("query") or title).strip()
        response = str(item.get("response") or item.get("text") or "").strip()

        subtitles = item.get("subtitles") or []
        if not response and isinstance(subtitles, list):
            response = "\n".join(
                str(s.get("name") or "").strip()
                for s in subtitles
                if isinstance(s, dict) and s.get("name")
            ).strip()

        messages: list[ChatMessage] = []
        if prompt:
            messages.append(ChatMessage(role="user", text=prompt, timestamp=ts))
        if response:
            messages.append(ChatMessage(role="assistant", text=response, timestamp=ts))

        if messages:
            convs.append(
                Conversation(
                    external_id=f"{source_path.stem}:{idx}",
                    title=title[:120],
                    source_app="gemini",
                    occurred_at=ensure_utc(ts),
                    messages=messages,
                    source_path=source_path,
                    register="operativo",
                )
            )
    return convs


def _parse_gemini_html(raw_html: str, source_path: Path) -> list[Conversation]:
    # Strip tags cleanly for Google Takeout MyActivity.html blocks
    blocks = re.split(r'<div class="outer-cell[^"]*">', raw_html)
    if len(blocks) <= 1:
        plain = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw_html))
        plain = " ".join(plain.split())
        if not plain:
            return []
        return [
            Conversation(
                external_id=source_path.stem,
                title=source_path.stem,
                source_app="gemini",
                occurred_at=datetime.fromtimestamp(source_path.stat().st_mtime, tz=timezone.utc),
                messages=[ChatMessage(role="user", text=plain)],
                source_path=source_path,
                register="operativo",
            )
        ]

    convs: list[Conversation] = []
    for idx, block in enumerate(blocks[1:], start=1):
        text = html_lib.unescape(re.sub(r"<br\s*/?>", "\n", block))
        text = html_lib.unescape(re.sub(r"<[^>]+>", " ", text))
        lines = [" ".join(ln.split()) for ln in text.splitlines()]
        lines = [ln for ln in lines if ln]
        if not lines:
            continue
        convs.append(
            Conversation(
                external_id=f"{source_path.stem}:{idx}",
                title=lines[0][:100],
                source_app="gemini",
                occurred_at=datetime.fromtimestamp(source_path.stat().st_mtime, tz=timezone.utc),
                messages=[ChatMessage(role="user", text="\n".join(lines))],
                source_path=source_path,
                register="operativo",
            )
        )
    return convs


def _parse_json_payload(data: Any, source_path: Path) -> list[Conversation]:
    if isinstance(data, list) and data:
        first = data[0]
        if isinstance(first, dict):
            if "mapping" in first:
                return [
                    c
                    for c in (_parse_chatgpt_conversation(item, source_path) for item in data)
                    if c is not None
                ]
            if "chat_messages" in first:
                return [
                    c
                    for c in (_parse_claude_conversation(item, source_path) for item in data)
                    if c is not None
                ]
        return _parse_gemini_json(data, source_path)

    if isinstance(data, dict):
        if "mapping" in data:
            conv = _parse_chatgpt_conversation(data, source_path)
            return [conv] if conv else []
        if "chat_messages" in data:
            conv = _parse_claude_conversation(data, source_path)
            return [conv] if conv else []
        return _parse_gemini_json(data, source_path)

    return []


def _parse_plain_text(raw_text: str, source_path: Path) -> list[Conversation]:
    cleaned = raw_text.strip()
    if not cleaned:
        return []
    mtime = datetime.fromtimestamp(source_path.stat().st_mtime, tz=timezone.utc)
    return [
        Conversation(
            external_id=source_path.stem,
            title=source_path.stem,
            source_app="text_note",
            occurred_at=mtime,
            messages=[ChatMessage(role="user", text=cleaned, timestamp=mtime)],
            source_path=source_path,
            register="operativo",
        )
    ]


def parse_ai_chat_file(file_path: Path) -> list[Conversation]:
    suffix = file_path.suffix.lower()
    if suffix == ".zip":
        results: list[Conversation] = []
        with zipfile.ZipFile(file_path, "r") as zf:
            for member in zf.namelist():
                lower_name = member.lower()
                if lower_name.endswith(".json"):
                    raw_bytes = zf.read(member)
                    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                    results.extend(_parse_json_payload(data, file_path))
                elif lower_name.endswith(".html"):
                    raw_bytes = zf.read(member)
                    results.extend(
                        _parse_gemini_html(
                            raw_bytes.decode("utf-8", errors="replace"), file_path
                        )
                    )
        return results

    if suffix == ".json":
        data = json.loads(file_path.read_text(encoding="utf-8", errors="replace"))
        return _parse_json_payload(data, file_path)

    if suffix in {".html", ".htm"}:
        return _parse_gemini_html(
            file_path.read_text(encoding="utf-8", errors="replace"), file_path
        )

    if suffix in {".md", ".txt"}:
        return _parse_plain_text(
            file_path.read_text(encoding="utf-8", errors="replace"), file_path
        )

    return []


def load_ai_chats(inbox_dir: Path) -> list[Conversation]:
    if not inbox_dir.exists():
        return []
    conversations: list[Conversation] = []
    for path in sorted(inbox_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".json", ".zip", ".html", ".htm", ".md", ".txt"}:
            continue
        conversations.extend(parse_ai_chat_file(path))
    return conversations
