from __future__ import annotations

import logging
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

from dotenv import load_dotenv
from pydantic import BaseModel, Field
from supabase import Client, create_client

from src.brain.crypto import encrypt_vault_text
from src.brain.extractor import (
    ExtractedDecision,
    ExtractedEssence,
    ExtractedMemoryAtom,
    ensure_project_id,
)
from src.brain.gemini_client import GeminiBrainClient
from src.ingest.parsers import Conversation
from src.ingest.parsers.ai_chats import load_ai_chats
from src.ingest.parsers.whatsapp import load_whatsapp_chats
from src.ingest.privacy_gate import PrivacyDecision, PrivacyGate, save_quarantined_local

logger = logging.getLogger("minic.ingest")

T = TypeVar("T")


class IngestExtractionPayload(BaseModel):
    has_signal: bool = Field(
        default=False,
        description="True solo si el bloque contiene hechos, decisiones, criterios o legado con valor real.",
    )
    memory_atoms: list[ExtractedMemoryAtom] = Field(default_factory=list)
    decisions: list[ExtractedDecision] = Field(default_factory=list)
    essence: list[ExtractedEssence] = Field(default_factory=list)


@dataclass
class IngestStats:
    total_scanned: int = 0
    skipped_cutoff: int = 0
    skipped_existing: int = 0
    quarantined: int = 0
    redacted: int = 0
    allowed: int = 0
    no_signal: int = 0
    atoms_inserted: int = 0
    decisions_inserted: int = 0
    essence_inserted: int = 0
    files_moved: int = 0
    redaction_counts: dict[str, int] = field(default_factory=dict)


_INGEST_SYSTEM = (
    "Sos el extractor de memoria histórica de dearbigC TWIN. "
    "Analizá el bloque conversacional ya sanitizado y determiná si tiene señal real (`has_signal`). "
    "Si es charla trivial, saludos, logística efímera o ruido sin valor futuro, devolvé `has_signal=false` y listas vacías. "
    "Si tiene señal, extraé únicamente hechos concretos (`memory_atoms`), decisiones con fundamento (`decisions`) "
    "y reflexiones/valores/mensajes para Karina (`essence`). "
    "Conservá el español rioplatense natural y normalizá `project_slug` en kebab-case cuando corresponda."
)


def load_data_dir() -> Path:
    env_path = Path(__file__).resolve().parents[2] / ".env.local"
    load_dotenv(env_path if env_path.exists() else ".env.local", override=False)
    return Path(os.getenv("DATA_DIR", "/media/dearbigc/DATOS/bigC"))


def load_supabase_client() -> Client:
    env_path = Path(__file__).resolve().parents[2] / ".env.local"
    load_dotenv(env_path if env_path.exists() else ".env.local", override=False)
    url = os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL")
    key = (
        os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_SECRET_KEY")
        or os.getenv("NEXT_SERVICE_ROLE_KEY")
    )
    if not url or not key:
        raise RuntimeError("Faltan SUPABASE_URL o SUPABASE_SERVICE_ROLE_KEY en .env.local")
    return create_client(url, key)


def _with_backoff(fn: Callable[[], T], *, max_attempts: int = 5) -> T:
    delay = 1.5
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            msg = str(exc).lower()
            retryable = any(
                code in msg for code in ("429", "503", "rate limit", "resource_exhausted", "unavailable")
            )
            if not retryable or attempt == max_attempts:
                raise
            logger.warning("Transient error (%s), retrying in %.1fs...", type(exc).__name__, delay)
            time.sleep(delay)
            delay *= 2.0
    raise RuntimeError("Unreachable")


def _source_type_for(conv: Conversation) -> str:
    return "whatsapp" if conv.source_app == "whatsapp" else "ai_chat"


def _hash_exists(supabase: Client, content_hash: str) -> bool:
    res = (
        supabase.table("raw_sources")
        .select("id")
        .eq("content_hash", content_hash)
        .limit(1)
        .execute()
    )
    return bool(res.data)


def _insert_raw_source_hash_only(
    supabase: Client,
    conv: Conversation,
    content_hash: str,
    privacy_status: str,
    extra_meta: dict[str, Any] | None = None,
) -> str:
    meta = conv.to_metadata()
    if extra_meta:
        meta.update(extra_meta)

    payload = {
        "source_type": _source_type_for(conv),
        "source_uri": str(conv.source_path) if conv.source_path else conv.external_id,
        "content_hash": content_hash,
        "content_text": None,  # Regla estricta: NO texto crudo en bulk whatsapp/ai_chat
        "occurred_at": conv.occurred_at.isoformat(),
        "privacy_status": privacy_status,
        "metadata": meta,
    }
    res = _with_backoff(
        lambda: supabase.table("raw_sources")
        .upsert(payload, on_conflict="content_hash")
        .execute()
    )
    if res.data:
        return str(res.data[0]["id"])
    row = (
        supabase.table("raw_sources")
        .select("id")
        .eq("content_hash", content_hash)
        .limit(1)
        .execute()
    )
    return str(row.data[0]["id"])


def collect_conversations(
    data_dir: Path,
    *,
    source: str,
    subdir: str | None = None,
) -> list[Conversation]:
    convs: list[Conversation] = []
    if source in {"ai_chats", "all"}:
        ai_dir = data_dir / "inbox" / "ai_chats"
        if subdir and source == "ai_chats":
            ai_dir = ai_dir / subdir
        convs.extend(load_ai_chats(ai_dir))
    if source in {"whatsapp", "all"}:
        wa_dir = data_dir / "inbox" / "whatsapp"
        convs.extend(load_whatsapp_chats(wa_dir, subdir=subdir if source == "whatsapp" else None))
    return convs


def _print_dry_run_block(
    idx: int,
    conv: Conversation,
    decision: PrivacyDecision,
    extraction: IngestExtractionPayload | None,
) -> None:
    red_txt = (
        ", ".join(f"{k}={v}" for k, v in decision.redactions.items())
        if decision.redactions
        else "ninguno"
    )
    print(
        f"\n[{idx}] {conv.occurred_at:%Y-%m-%d %H:%M} | {conv.source_app} ({conv.register}) | {conv.title}"
    )
    print(f"    PrivacyGate: {decision.action} | Secretos redactados: {red_txt}")
    if decision.action == "QUARANTINE":
        print(
            f"    Motivo cuarentena: {decision.quarantine_category} - {decision.quarantine_reason}"
        )
        return
    if extraction is None or not extraction.has_signal:
        print("    Extracción: sin señal relevante (solo se registraría content_hash)")
        return
    print(
        f"    Extracción: átomos={len(extraction.memory_atoms)}, "
        f"decisiones={len(extraction.decisions)}, esencia={len(extraction.essence)}"
    )
    for atom in extraction.memory_atoms[:3]:
        print(f"      • [atom:{atom.category}] {atom.content[:110]}")
    for dec in extraction.decisions[:2]:
        print(f"      • [decision] {dec.title}: {dec.decision[:100]}")
    for ess in extraction.essence[:2]:
        print(f"      • [essence for_karina={ess.for_karina}] {ess.content[:100]}")


def run_ingest(
    *,
    source: str = "all",
    subdir: str | None = None,
    after: datetime | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    strict_local: bool = False,
    move_processed: bool = False,
) -> IngestStats:
    data_dir = load_data_dir()
    gate = PrivacyGate(strict_local=strict_local)
    gemini = GeminiBrainClient()
    supabase = None if dry_run else load_supabase_client()

    all_convs = collect_conversations(data_dir, source=source, subdir=subdir)
    stats = IngestStats()
    processed_files: dict[Path, bool] = {}

    for conv in all_convs:
        if limit is not None and stats.total_scanned >= limit:
            break

        if after is not None and conv.occurred_at < after:
            stats.skipped_cutoff += 1
            continue

        stats.total_scanned += 1
        if conv.source_path:
            processed_files.setdefault(conv.source_path, True)

        c_hash = conv.content_hash()
        if not dry_run and supabase is not None and _hash_exists(supabase, c_hash):
            stats.skipped_existing += 1
            continue

        raw_text = conv.render_text()
        p_decision = gate.inspect(raw_text)

        for k, v in p_decision.redactions.items():
            stats.redaction_counts[k] = stats.redaction_counts.get(k, 0) + v

        if p_decision.action == "QUARANTINE":
            stats.quarantined += 1
            if dry_run:
                _print_dry_run_block(stats.total_scanned, conv, p_decision, None)
            else:
                save_quarantined_local(
                    data_dir,
                    content_hash=c_hash,
                    occurred_at=conv.occurred_at,
                    source_type=_source_type_for(conv),
                    source_uri=str(conv.source_path or conv.external_id),
                    raw_text=raw_text,
                    decision=p_decision,
                )
                assert supabase is not None
                _insert_raw_source_hash_only(
                    supabase,
                    conv,
                    c_hash,
                    "quarantined_local",
                    {"quarantine_category": p_decision.quarantine_category},
                )
            continue

        if p_decision.action == "REDACTED":
            stats.redacted += 1
        else:
            stats.allowed += 1

        extraction = _with_backoff(
            lambda: gemini.generate_structured(
                prompt=f"Bloque ({conv.occurred_at:%Y-%m-%d}, origen={conv.source_app}):\n{p_decision.sanitized_text}",
                schema=IngestExtractionPayload,
                system_instruction=_INGEST_SYSTEM,
            )
        )

        if dry_run:
            _print_dry_run_block(stats.total_scanned, conv, p_decision, extraction)
            continue

        assert supabase is not None
        raw_source_id = _insert_raw_source_hash_only(
            supabase,
            conv,
            c_hash,
            p_decision.privacy_status,
            {"redactions": p_decision.redactions} if p_decision.redactions else None,
        )

        if not extraction.has_signal:
            stats.no_signal += 1
            continue

        for atom in extraction.memory_atoms:
            if not atom.content.strip():
                continue
            project_id = ensure_project_id(supabase, atom.project_slug)
            embedding = _with_backoff(
                lambda c=atom.content: gemini.embed_text(c, mode="document")
            )
            _with_backoff(
                lambda a=atom, pid=project_id, emb=embedding: supabase.table("memory_atoms")
                .insert(
                    {
                        "project_id": pid,
                        "raw_source_id": raw_source_id,
                        "atom_type": a.category.strip() or "fact",
                        "content": a.content.strip(),
                        "metadata": {
                            "category": a.category.strip() or "fact",
                            "confidence": a.confidence,
                            "occurred_at": conv.occurred_at.isoformat(),
                        },
                        "embedding": emb,
                        "created_at": conv.occurred_at.isoformat(),
                    }
                )
                .execute()
            )
            stats.atoms_inserted += 1

        for dec in extraction.decisions:
            if not dec.decision.strip():
                continue
            project_id = ensure_project_id(supabase, dec.project_slug)
            embed_text = f"{dec.title}: {dec.decision}. Motivo: {dec.rationale}"
            embedding = _with_backoff(
                lambda txt=embed_text: gemini.embed_text(txt, mode="document")
            )
            _with_backoff(
                lambda d=dec, pid=project_id, emb=embedding: supabase.table("decisions_log")
                .insert(
                    {
                        "project_id": pid,
                        "raw_source_id": raw_source_id,
                        "title": d.title.strip(),
                        "decision": d.decision.strip(),
                        "alternatives_rejected": [
                            alt.strip() for alt in d.alternatives_rejected if alt.strip()
                        ],
                        "rationale": d.rationale.strip(),
                        "embedding": emb,
                        "created_at": conv.occurred_at.isoformat(),
                    }
                )
                .execute()
            )
            stats.decisions_inserted += 1

        is_karina_source = conv.register == "karina"
        for ess in extraction.essence:
            if not ess.content.strip():
                continue
            for_karina = ess.for_karina or is_karina_source
            register = "karina" if for_karina else conv.register
            encrypted_text, is_encrypted = encrypt_vault_text(ess.content.strip())
            embedding = _with_backoff(
                lambda txt=ess.content: gemini.embed_text(txt, mode="document")
            )
            _with_backoff(
                lambda e=ess, fk=for_karina, reg=register, enc=encrypted_text, is_enc=is_encrypted, emb=embedding: supabase.table(
                    "essence_vault"
                )
                .insert(
                    {
                        "raw_source_id": raw_source_id,
                        "content": enc,
                        "for_karina": fk,
                        "kind": "legacy_fact" if fk else "reflection",
                        "register": reg,
                        "source_label": conv.source_app,
                        "is_encrypted": is_enc,
                        "embedding": emb,
                        "created_at": conv.occurred_at.isoformat(),
                    }
                )
                .execute()
            )
            stats.essence_inserted += 1

    if not dry_run and move_processed:
        dest_dir = data_dir / "processed" / f"{datetime.now(timezone.utc):%Y-%m-%d}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        for src_path, ok in processed_files.items():
            if ok and src_path.exists():
                shutil.move(str(src_path), str(dest_dir / src_path.name))
                stats.files_moved += 1

    return stats
