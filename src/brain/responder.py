from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from supabase import Client

from src.brain.context_loader import (
    DEFAULT_BRAIN_DIR,
    build_system_prompt,
    is_layer2_rag_enabled,
)
from src.brain.crypto import decrypt_vault_text
from src.brain.gemini_client import GeminiBrainClient

QUANT_FREEZE_END = date(2027, 1, 15)


def fetch_style_samples(
    supabase: Client,
    *,
    register: str = "operativo",
    limit: int = 4,
) -> list[str]:
    response = (
        supabase.table("essence_vault")
        .select("content, is_encrypted")
        .eq("kind", "style_sample")
        .eq("register", register)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    samples: list[str] = []
    for row in response.data or []:
        text = decrypt_vault_text(row.get("content"), bool(row.get("is_encrypted")))
        if text:
            samples.append(text)
    return samples


def fetch_karina_legacy_context(
    supabase: Client,
    *,
    limit: int = 12,
) -> list[str]:
    response = (
        supabase.table("essence_vault")
        .select("content, is_encrypted, created_at, audio_path")
        .eq("for_karina", True)
        .neq("kind", "style_sample")
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    items: list[str] = []
    for row in response.data or []:
        text = decrypt_vault_text(row.get("content"), bool(row.get("is_encrypted")))
        if not text:
            continue
        date_str = str(row.get("created_at", ""))[:10]
        audio = f" (audio: {row['audio_path']})" if row.get("audio_path") else ""
        items.append(f"[{date_str}]{audio} {text}")
    return items


def search_brain_hybrid(
    supabase: Client,
    gemini: GeminiBrainClient,
    query_text: str,
    *,
    match_count: int = 8,
    filter_project_slug: str | None = None,
) -> list[dict[str, Any]]:
    query_embedding = gemini.embed_text(query_text, mode="query")
    response = supabase.rpc(
        "search_brain",
        {
            "query_text": query_text,
            "query_embedding": query_embedding,
            "match_count": match_count,
            "filter_project_slug": filter_project_slug,
        },
    ).execute()
    return list(response.data or [])


def fetch_recent_history(
    supabase: Client,
    chat_id: int,
    *,
    limit: int = 8,
) -> list[dict[str, Any]]:
    response = (
        supabase.table("chat_history")
        .select("role, content, created_at")
        .eq("chat_id", chat_id)
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    rows = list(response.data or [])
    rows.reverse()
    return rows


def append_chat_turn(
    supabase: Client,
    chat_id: int,
    role: str,
    content: str,
    raw_source_id: str | None = None,
) -> None:
    supabase.table("chat_history").insert(
        {
            "chat_id": chat_id,
            "role": role,
            "content": content,
            "raw_source_id": raw_source_id,
        }
    ).execute()


def _format_memories(hits: list[dict[str, Any]]) -> str:
    if not hits:
        return "Sin recuerdos ni decisiones previas relevantes en la base."

    lines: list[str] = []
    for idx, hit in enumerate(hits, start=1):
        source = hit.get("source_table", "memory")
        date_str = str(hit.get("created_at", ""))[:10]
        proj = hit.get("project_slug") or "general"
        score = hit.get("combined_score")
        score_txt = f"{float(score):.3f}" if score is not None else "n/a"
        content = str(hit.get("content", "")).strip()
        lines.append(
            f"{idx}. [{source} | proyecto={proj} | fecha={date_str} | score={score_txt}] {content}"
        )
    return "\n".join(lines)


def _format_history(history: list[dict[str, Any]]) -> str:
    if not history:
        return "Sin historial reciente."
    lines: list[str] = []
    for turn in history:
        role_label = "Usuario" if turn.get("role") == "user" else "TWIN"
        lines.append(f"{role_label}: {str(turn.get('content', '')).strip()}")
    return "\n".join(lines)


def generate_twin_reply(
    supabase: Client,
    gemini: GeminiBrainClient,
    chat_id: int,
    user_text: str,
    *,
    raw_source_id: str | None = None,
    brain_dir: Path = DEFAULT_BRAIN_DIR,
    register: str = "operativo",
    persist_history: bool = True,
) -> str:
    base_prompt = build_system_prompt(mode=register, brain_dir=brain_dir)
    history = fetch_recent_history(supabase, chat_id, limit=8) if persist_history else []

    rag_block = ""
    if is_layer2_rag_enabled():
        hits = search_brain_hybrid(supabase, gemini, user_text, match_count=8)
        rag_block = (
            "\n\n--- EVIDENCIA HISTÓRICA CAPA 2 (SUBORDINADA A CAPA 1) ---\n"
            f"{_format_memories(hits)}"
        )

    legacy_block = ""
    if register == "karina":
        legacy_items = fetch_karina_legacy_context(supabase, limit=12)
        legacy_txt = (
            "\n".join(f"- {it}" for it in legacy_items)
            if legacy_items
            else "Sin notas de legado cargadas."
        )
        style_samples = fetch_style_samples(supabase, register="karina", limit=4)
        samples_txt = (
            "\n\n--- MUESTRAS DE VOZ (karina) ---\n"
            + "\n".join(f"- {s}" for s in style_samples)
            if style_samples
            else ""
        )
        legacy_block = (
            f"{samples_txt}\n\n"
            "--- BÓVEDA DE LEGADO (for_karina=true, DESCIFRADA) ---\n"
            f"{legacy_txt}"
        )

    system_instruction = (
        f"{base_prompt}"
        f"{rag_block}"
        f"{legacy_block}\n\n"
        "--- CONVERSACIÓN RECIENTE (ÚLTIMOS 8 TURNOS) ---\n"
        f"{_format_history(history)}"
    )

    reply = gemini.generate_chat(user_text, system_instruction=system_instruction)
    if not reply:
        reply = "Recibido."

    if persist_history:
        append_chat_turn(supabase, chat_id, "user", user_text, raw_source_id=raw_source_id)
        append_chat_turn(supabase, chat_id, "assistant", reply)
    return reply


def evaluate_veto(
    gemini: GeminiBrainClient,
    idea: str,
    *,
    brain_dir: Path = DEFAULT_BRAIN_DIR,
) -> str:
    """Evaluate an idea strictly against 02_anti_portfolio_blacklist.md and 01_operator_dna.md."""
    dna = (brain_dir / "layer1" / "01_operator_dna.md").read_text(encoding="utf-8")
    blacklist = (brain_dir / "layer1" / "02_anti_portfolio_blacklist.md").read_text(
        encoding="utf-8"
    )
    system_instruction = (
        "Sos el filtro binario KILL/PASS de bigc_twin.\n"
        "Evaluá la idea estrictamente contra la Blacklist y los Límites del Operador.\n"
        "Formato OBLIGATORIO (máximo 5 líneas en total):\n"
        "VEREDICTO: KILL o PASS\n"
        "REGLA: <regla exacta violada o 'Ninguna'>\n"
        "MOTIVO: <explicación seca en 1-2 líneas en español rioplatense>\n\n"
        f"=== 01_operator_dna.md ===\n{dna}\n\n"
        f"=== 02_anti_portfolio_blacklist.md ===\n{blacklist}"
    )
    return gemini.generate_chat(f"Idea a evaluar:\n{idea.strip()}", system_instruction=system_instruction)


def summarize_seeds(
    *,
    brain_dir: Path = DEFAULT_BRAIN_DIR,
    today: date | None = None,
) -> str:
    """Summarize 04_active_seeds_state.md and compute days remaining for quant.i4bc.com code-freeze."""
    ref_day = today or date.today()
    days_left = max((QUANT_FREEZE_END - ref_day).days, 0)
    freeze_status = (
        f"Faltan {days_left} días (hasta 2027-01-15)"
        if ref_day < QUANT_FREEZE_END
        else "FINALIZADO (desde 2027-01-15)"
    )
    seeds_text = (brain_dir / "layer1" / "04_active_seeds_state.md").read_text(
        encoding="utf-8"
    ).strip()
    return (
        f"⏳ Code-freeze `quant.i4bc.com`: {freeze_status}\n\n"
        f"{seeds_text}"
    )


def run_rompe_molde(
    gemini: GeminiBrainClient,
    topic: str | None = None,
    *,
    brain_dir: Path = DEFAULT_BRAIN_DIR,
) -> str:
    """Trigger full 03_rompe_molde_protocol.md pipeline with Mechanical Self-Audit."""
    system_instruction = build_system_prompt(mode="operativo", brain_dir=brain_dir)
    focus = f" sobre el foco: {topic.strip()}" if topic and topic.strip() else ""
    prompt = (
        f"Ejecutá el protocolo completo `03_rompe_molde_protocol.md`{focus}. "
        "Aplicá Fases 1 a 4, matá en silencio toda candidata que falle un control, "
        "y devolvé únicamente las sobrevivientes con su bloque `AUDITORÍA KILL-CRITIC` "
        "(Mayor punto de falla real, Riesgo fiscal/legal, Prueba mínima de 48h)."
    )
    return gemini.generate_chat(prompt, system_instruction=system_instruction)
