from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from supabase import Client, create_client
from telegram import Message, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from src.brain.context_loader import inspect_brain_files, is_layer2_rag_enabled
from src.brain.crypto import VaultCryptoError
from src.brain.extractor import (
    ExtractionSummary,
    extract_and_store,
    record_explicit_decision,
    record_explicit_legacy,
    transcribe_and_update_raw_source,
)
from src.brain.gemini_client import GeminiBrainClient
from src.brain.responder import (
    evaluate_veto,
    generate_twin_reply,
    run_rompe_molde,
    search_brain_hybrid,
    summarize_seeds,
)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("minic.bot")


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_user_id: int
    supabase_url: str
    supabase_key: str
    data_dir: Path


def load_settings() -> Settings:
    env_path = Path(__file__).resolve().parents[2] / ".env.local"
    load_dotenv(env_path if env_path.exists() else ".env.local", override=False)

    token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM_BOT_API_KEY")
    allowed_raw = os.getenv("TELEGRAM_ALLOWED_USER_ID")
    supabase_url = os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL")
    supabase_key = (
        os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_SECRET_KEY")
        or os.getenv("NEXT_SERVICE_ROLE_KEY")
    )
    data_dir = Path(os.getenv("DATA_DIR", "/media/dearbigc/DATOS/bigC"))

    missing: list[str] = []
    if not token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not allowed_raw:
        missing.append("TELEGRAM_ALLOWED_USER_ID")
    if not supabase_url:
        missing.append("SUPABASE_URL")
    if not supabase_key:
        missing.append("SUPABASE_SERVICE_ROLE_KEY")

    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}"
        )

    try:
        allowed_user_id = int(allowed_raw)  # type: ignore[arg-type]
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_ALLOWED_USER_ID must be an integer") from exc

    return Settings(
        telegram_bot_token=token,  # type: ignore[arg-type]
        allowed_user_id=allowed_user_id,
        supabase_url=supabase_url,  # type: ignore[arg-type]
        supabase_key=supabase_key,  # type: ignore[arg-type]
        data_dir=data_dir,
    )


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


async def auth_middleware(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    settings: Settings = context.bot_data["settings"]
    user = update.effective_user
    if user is None or user.id != settings.allowed_user_id:
        logger.warning(
            "Blocked unauthorized update from user_id=%s",
            user.id if user else None,
        )
        raise ApplicationHandlerStop


def _check_supabase(supabase: Client) -> None:
    supabase.table("projects").select("id").limit(1).execute()


def _check_data_dir_writable(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    probe = data_dir / f".ping_probe_{os.getpid()}"
    probe.write_text("ok", encoding="utf-8")
    probe.unlink()


def _upsert_raw_source(supabase: Client, payload: dict[str, Any]) -> str | None:
    res = (
        supabase.table("raw_sources")
        .upsert(payload, on_conflict="content_hash")
        .execute()
    )
    if res.data:
        return str(res.data[0]["id"])
    row = (
        supabase.table("raw_sources")
        .select("id")
        .eq("content_hash", payload["content_hash"])
        .limit(1)
        .execute()
    )
    return str(row.data[0]["id"]) if row.data else None


async def _download_audio_message(
    message: Message,
    context: ContextTypes.DEFAULT_TYPE,
    settings: Settings,
) -> tuple[Path, str, Any]:
    media = message.voice or message.audio
    if media is None:
        raise ValueError("Message has no voice or audio")

    now = datetime.now(timezone.utc)
    target_dir = settings.data_dir / "vault" / "audio" / f"{now:%Y}" / f"{now:%m}"
    target_dir.mkdir(parents=True, exist_ok=True)

    ext = (
        ".ogg"
        if message.voice
        else Path(getattr(media, "file_name", None) or "audio.mp3").suffix or ".mp3"
    )
    filename = f"{now:%Y%m%dT%H%M%SZ}_{media.file_unique_id}{ext}"
    target_path = target_dir / filename

    tg_file = await context.bot.get_file(media.file_id)
    await tg_file.download_to_drive(custom_path=target_path)
    content_hash = await asyncio.to_thread(sha256_file, target_path)
    return target_path, content_hash, media


async def _respond_and_extract(
    message: Message,
    supabase: Client,
    gemini: GeminiBrainClient,
    text: str,
    raw_source_id: str | None,
    *,
    audio_path: str | None = None,
) -> None:
    reply_task = asyncio.to_thread(
        generate_twin_reply,
        supabase,
        gemini,
        message.chat_id,
        text,
        raw_source_id=raw_source_id,
    )

    if is_layer2_rag_enabled():
        extract_task = asyncio.to_thread(
            extract_and_store,
            supabase,
            gemini,
            text,
            raw_source_id,
            audio_path=audio_path,
        )
        reply_res, extract_res = await asyncio.gather(
            reply_task, extract_task, return_exceptions=True
        )
    else:
        try:
            reply_res = await reply_task
        except Exception as exc:
            reply_res = exc
        extract_res = None

    if isinstance(reply_res, Exception):
        logger.exception("Twin reply failed", exc_info=reply_res)
        reply_text = "No pude generar respuesta con Gemini, pero el mensaje quedó registrado."
    else:
        reply_text = reply_res

    if isinstance(extract_res, Exception):
        logger.exception("Memory extraction failed", exc_info=extract_res)
    elif isinstance(extract_res, ExtractionSummary):
        footer = extract_res.format_footer()
        if footer:
            reply_text = f"{reply_text}\n\n{footer}"

    await message.reply_text(reply_text)


async def ping_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if update.message is None:
        return

    settings: Settings = context.bot_data["settings"]
    supabase: Client = context.bot_data["supabase"]

    db_status = "OK"
    try:
        await asyncio.to_thread(_check_supabase, supabase)
    except Exception as exc:
        logger.exception("Supabase health check failed")
        db_status = f"ERROR ({type(exc).__name__})"

    fs_status = "OK"
    try:
        await asyncio.to_thread(_check_data_dir_writable, settings.data_dir)
    except Exception as exc:
        logger.exception("DATA_DIR write check failed")
        fs_status = f"ERROR ({type(exc).__name__})"

    await update.message.reply_text(
        f"pong\nSupabase: {db_status}\nStorage ({settings.data_dir}): {fs_status}"
    )


async def decision_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None:
        return

    text = " ".join(context.args).strip()
    if not text and message.reply_to_message and message.reply_to_message.text:
        text = message.reply_to_message.text.strip()

    if not text:
        await message.reply_text("Uso: /decision <texto de la decisión y motivo>")
        return

    supabase: Client = context.bot_data["supabase"]
    gemini: GeminiBrainClient = context.bot_data["gemini"]

    await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.TYPING)

    content_hash = sha256_bytes(
        f"telegram:decision:{message.chat_id}:{message.message_id}:{text}".encode("utf-8")
    )
    raw_source_id = await asyncio.to_thread(
        _upsert_raw_source,
        supabase,
        {
            "source_type": "telegram_decision",
            "source_uri": f"telegram://chat/{message.chat_id}/msg/{message.message_id}",
            "content_hash": content_hash,
            "content_text": text,
            "metadata": {
                "chat_id": message.chat_id,
                "message_id": message.message_id,
            },
        },
    )

    saved = await asyncio.to_thread(
        record_explicit_decision, supabase, gemini, text, raw_source_id
    )
    rejected = (
        ", ".join(saved.alternatives_rejected)
        if saved.alternatives_rejected
        else "ninguna especificada"
    )
    await message.reply_text(
        f"Decisión registrada:\n"
        f"• Título: {saved.title}\n"
        f"• Decisión: {saved.decision}\n"
        f"• Descartado: {rejected}\n"
        f"• Motivo: {saved.rationale}"
    )


async def legacy_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None:
        return

    settings: Settings = context.bot_data["settings"]
    supabase: Client = context.bot_data["supabase"]
    gemini: GeminiBrainClient = context.bot_data["gemini"]

    await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.TYPING)

    arg_text = " ".join(context.args).strip()
    reply_msg = message.reply_to_message
    audio_path_str: str | None = None
    raw_source_id: str | None = None
    legacy_text = arg_text

    if reply_msg and (reply_msg.voice or reply_msg.audio):
        target_path, content_hash, media = await _download_audio_message(
            reply_msg, context, settings
        )
        audio_path_str = str(target_path)
        raw_source_id = await asyncio.to_thread(
            _upsert_raw_source,
            supabase,
            {
                "source_type": "telegram_audio",
                "source_uri": audio_path_str,
                "content_hash": content_hash,
                "content_text": reply_msg.caption.strip() if reply_msg.caption else None,
                "metadata": {
                    "chat_id": reply_msg.chat_id,
                    "message_id": reply_msg.message_id,
                    "duration": getattr(media, "duration", None),
                    "mime_type": getattr(media, "mime_type", None),
                },
            },
        )
        transcript = await asyncio.to_thread(
            transcribe_and_update_raw_source,
            supabase,
            gemini,
            raw_source_id,  # type: ignore[arg-type]
            target_path,
            reply_msg.caption,
        )
        legacy_text = f"{arg_text}\n\n{transcript}".strip() if arg_text else transcript
    elif reply_msg and reply_msg.text:
        combined = f"{arg_text}\n\n{reply_msg.text.strip()}".strip() if arg_text else reply_msg.text.strip()
        legacy_text = combined

    if not legacy_text:
        await message.reply_text(
            "Uso: /legado <texto> o respondé /legado a una nota de voz/texto."
        )
        return

    if raw_source_id is None:
        content_hash = sha256_bytes(
            f"telegram:legacy:{message.chat_id}:{message.message_id}:{legacy_text}".encode("utf-8")
        )
        raw_source_id = await asyncio.to_thread(
            _upsert_raw_source,
            supabase,
            {
                "source_type": "telegram_legacy",
                "source_uri": f"telegram://chat/{message.chat_id}/msg/{message.message_id}",
                "content_hash": content_hash,
                "content_text": legacy_text,
                "metadata": {
                    "chat_id": message.chat_id,
                    "message_id": message.message_id,
                },
            },
        )

    try:
        await asyncio.to_thread(
            record_explicit_legacy,
            supabase,
            gemini,
            legacy_text,
            raw_source_id,
            audio_path=audio_path_str,
        )
    except VaultCryptoError as exc:
        await message.reply_text(f"Error de cifrado (fail-closed): {exc}")
        return
    extra = f"\nAudio: {audio_path_str}" if audio_path_str else ""
    await message.reply_text(f"Guardado cifrado en essence_vault (for_karina=true).{extra}")


async def modo_karina_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None:
        return

    query = " ".join(context.args).strip()
    if not query:
        await message.reply_text("Uso: /modo_karina <pregunta>")
        return

    supabase: Client = context.bot_data["supabase"]
    gemini: GeminiBrainClient = context.bot_data["gemini"]

    await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.TYPING)

    try:
        reply = await asyncio.to_thread(
            generate_twin_reply,
            supabase,
            gemini,
            message.chat_id,
            query,
            register="karina",
            persist_history=False,
        )
    except VaultCryptoError as exc:
        await message.reply_text(f"Error de cifrado (fail-closed): {exc}")
        return

    await message.reply_text(f"[Modo Legado / Karina]\n\n{reply}")


async def search_debug_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None:
        return

    query = " ".join(context.args).strip()
    if not query:
        await message.reply_text("Uso: /buscar <consulta>")
        return

    supabase: Client = context.bot_data["supabase"]
    gemini: GeminiBrainClient = context.bot_data["gemini"]

    hits = await asyncio.to_thread(search_brain_hybrid, supabase, gemini, query, match_count=8)
    if not hits:
        await message.reply_text("Sin resultados en search_brain.")
        return

    lines = [f"Resultados para: {query}\n"]
    for idx, hit in enumerate(hits, start=1):
        source = hit.get("source_table", "?")
        date_str = str(hit.get("created_at", ""))[:10]
        sim = float(hit.get("combined_score") or 0.0)
        vec = float(hit.get("vector_score") or 0.0)
        txt = float(hit.get("text_score") or 0.0)
        snippet = str(hit.get("content", "")).strip()
        if len(snippet) > 220:
            snippet = snippet[:217] + "..."
        lines.append(
            f"{idx}. [{source}] {date_str} | comb={sim:.3f} (vec={vec:.3f}, fts={txt:.3f})\n{snippet}"
        )

    await message.reply_text("\n\n".join(lines))


def _fetch_memory_counts(supabase: Client) -> dict[str, int]:
    tables = [
        "projects",
        "raw_sources",
        "memory_atoms",
        "decisions_log",
        "essence_vault",
    ]
    counts: dict[str, int] = {}
    for table in tables:
        res = supabase.table(table).select("id", count="exact", head=True).execute()
        counts[table] = int(res.count or 0)
    return counts


async def memory_stats_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if update.message is None:
        return

    supabase: Client = context.bot_data["supabase"]
    counts = await asyncio.to_thread(_fetch_memory_counts, supabase)
    lines = ["Estado de memoria en Supabase:"]
    for table, count in counts.items():
        lines.append(f"• {table}: {count}")
    await update.message.reply_text("\n".join(lines))


async def reload_brain_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if update.message is None:
        return
    loaded = inspect_brain_files(mode="operativo")
    lines = ["Capa 1 recargada desde disco:"]
    for item in loaded:
        lines.append(f"• {item.relative_path} ({item.size_bytes} bytes)")
    lines.append(f"ENABLE_LAYER2_RAG={str(is_layer2_rag_enabled()).lower()}")
    await update.message.reply_text("\n".join(lines))


async def veto_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None:
        return
    idea = " ".join(context.args).strip()
    if not idea:
        await message.reply_text("Uso: /veto <idea>")
        return
    gemini: GeminiBrainClient = context.bot_data["gemini"]
    await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.TYPING)
    verdict = await asyncio.to_thread(evaluate_veto, gemini, idea)
    await message.reply_text(verdict)


async def seeds_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    if update.message is None:
        return
    summary = summarize_seeds()
    await update.message.reply_text(summary)


async def rompe_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None:
        return
    topic = " ".join(context.args).strip() or None
    gemini: GeminiBrainClient = context.bot_data["gemini"]
    await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.TYPING)
    output = await asyncio.to_thread(run_rompe_molde, gemini, topic)
    await message.reply_text(output)


async def text_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or not message.text:
        return

    supabase: Client = context.bot_data["supabase"]
    gemini: GeminiBrainClient = context.bot_data["gemini"]
    text = message.text.strip()

    await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.TYPING)

    content_hash = sha256_bytes(
        f"telegram:{message.chat_id}:{message.message_id}:{text}".encode("utf-8")
    )
    payload = {
        "source_type": "telegram_text",
        "source_uri": f"telegram://chat/{message.chat_id}/msg/{message.message_id}",
        "content_hash": content_hash,
        "content_text": text,
        "metadata": {
            "chat_id": message.chat_id,
            "message_id": message.message_id,
            "date": message.date.isoformat() if message.date else None,
        },
    }

    raw_source_id = await asyncio.to_thread(_upsert_raw_source, supabase, payload)
    await _respond_and_extract(message, supabase, gemini, text, raw_source_id)


async def audio_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    message = update.message
    if message is None or (message.voice is None and message.audio is None):
        return

    settings: Settings = context.bot_data["settings"]
    supabase: Client = context.bot_data["supabase"]
    gemini: GeminiBrainClient = context.bot_data["gemini"]

    await context.bot.send_chat_action(chat_id=message.chat_id, action=ChatAction.TYPING)

    target_path, content_hash, media = await _download_audio_message(
        message, context, settings
    )
    audio_path_str = str(target_path)

    payload = {
        "source_type": "telegram_audio",
        "source_uri": audio_path_str,
        "content_hash": content_hash,
        "content_text": message.caption.strip() if message.caption else None,
        "metadata": {
            "chat_id": message.chat_id,
            "message_id": message.message_id,
            "duration": getattr(media, "duration", None),
            "mime_type": getattr(media, "mime_type", None),
            "file_size": getattr(media, "file_size", None),
            "date": message.date.isoformat() if message.date else None,
        },
    }

    raw_source_id = await asyncio.to_thread(_upsert_raw_source, supabase, payload)
    if not raw_source_id:
        await message.reply_text("Audio guardado, pero no pude obtener raw_source_id.")
        return

    transcript = await asyncio.to_thread(
        transcribe_and_update_raw_source,
        supabase,
        gemini,
        raw_source_id,
        target_path,
        message.caption,
    )
    if not transcript:
        await message.reply_text("Audio guardado, pero la transcripción salió vacía.")
        return

    await _respond_and_extract(
        message,
        supabase,
        gemini,
        transcript,
        raw_source_id,
        audio_path=audio_path_str,
    )


def main() -> None:
    settings = load_settings()
    supabase = create_client(settings.supabase_url, settings.supabase_key)
    gemini = GeminiBrainClient()

    app = Application.builder().token(settings.telegram_bot_token).build()
    app.bot_data["settings"] = settings
    app.bot_data["supabase"] = supabase
    app.bot_data["gemini"] = gemini

    app.add_handler(TypeHandler(Update, auth_middleware), group=-1)
    app.add_handler(CommandHandler("ping", ping_handler))
    app.add_handler(CommandHandler("decision", decision_handler))
    app.add_handler(CommandHandler("legado", legacy_handler))
    app.add_handler(CommandHandler("modo_karina", modo_karina_handler))
    app.add_handler(CommandHandler("buscar", search_debug_handler))
    app.add_handler(CommandHandler("memoria", memory_stats_handler))
    app.add_handler(CommandHandler("reload_brain", reload_brain_handler))
    app.add_handler(CommandHandler("veto", veto_handler))
    app.add_handler(CommandHandler("seeds", seeds_handler))
    app.add_handler(CommandHandler("rompe", rompe_handler))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, audio_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

    logger.info(
        "Starting dearbigC TWIN bot (embed=%s, fast=%s, chat=%s)...",
        gemini.config.embed_model,
        gemini.config.fast_model,
        gemini.config.chat_model,
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
