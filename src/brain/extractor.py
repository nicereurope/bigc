from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field
from supabase import Client

from src.brain.crypto import encrypt_vault_text
from src.brain.gemini_client import GeminiBrainClient

logger = logging.getLogger("minic.extractor")


class ExtractedMemoryAtom(BaseModel):
    content: str = Field(description="Hecho concreto, criterio, idea o contexto útil")
    category: str = Field(
        default="fact",
        description="Categoría breve: fact, preference, idea, context, person, task",
    )
    project_slug: str | None = Field(
        default=None,
        description="Slug kebab-case del proyecto si aplica (ej: minic, archi), o null",
    )
    confidence: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description="Confianza de 0.0 a 1.0",
    )


class ExtractedDecision(BaseModel):
    project_slug: str | None = Field(
        default=None,
        description="Slug kebab-case del proyecto si aplica, o null",
    )
    title: str = Field(description="Título corto de la decisión (3-8 palabras)")
    decision: str = Field(description="Qué se decidió concretamente")
    alternatives_rejected: list[str] = Field(
        default_factory=list,
        description="Alternativas descartadas si se mencionan",
    )
    rationale: str = Field(description="Motivo o fundamento de la decisión")


class ExtractedEssence(BaseModel):
    content: str = Field(
        description="Reflexión profunda, valor personal, filosofía de vida o mensaje para Karina"
    )
    for_karina: bool = Field(
        default=False,
        description="True si menciona explícitamente a Karina o es un mensaje/legado para ella",
    )


class ExtractionPayload(BaseModel):
    memory_atoms: list[ExtractedMemoryAtom] = Field(default_factory=list)
    decisions: list[ExtractedDecision] = Field(default_factory=list)
    essence: list[ExtractedEssence] = Field(default_factory=list)


class SingleDecisionPayload(BaseModel):
    project_slug: str | None = None
    title: str
    decision: str
    alternatives_rejected: list[str] = Field(default_factory=list)
    rationale: str


@dataclass(frozen=True)
class ExtractionSummary:
    memories_saved: int = 0
    decisions_saved: int = 0
    essence_saved: int = 0

    @property
    def total(self) -> int:
        return self.memories_saved + self.decisions_saved + self.essence_saved

    def format_footer(self) -> str | None:
        if self.total == 0:
            return None
        parts: list[str] = []
        if self.decisions_saved:
            label = "decisión" if self.decisions_saved == 1 else "decisiones"
            parts.append(f"{self.decisions_saved} {label}")
        if self.memories_saved:
            label = "memoria" if self.memories_saved == 1 else "memorias"
            parts.append(f"{self.memories_saved} {label}")
        if self.essence_saved:
            label = "legado" if self.essence_saved == 1 else "legados"
            parts.append(f"{self.essence_saved} {label}")
        return f"_💾 Guardado: {', '.join(parts)}_"


_EXTRACTION_SYSTEM = (
    "Sos el extractor de memoria de dearbigC TWIN. "
    "Analizá el mensaje del usuario y extraé ÚNICAMENTE información con valor real a futuro: "
    "hechos concretos, preferencias, criterios técnicos/personales, contexto de proyectos, "
    "decisiones tomadas con su fundamento, o reflexiones/valores/mensajes de legado. "
    "IGNORÁ saludos ('hola', 'buen día'), pruebas ('ping', 'test'), acuses o ruido trivial: "
    "en esos casos devolvé listas vacías. "
    "Mantené el idioma y tono original del usuario (español rioplatense cuando corresponda). "
    "Si se menciona un proyecto específico, normalizá project_slug en kebab-case (ej: minic, archi)."
)


def _normalize_slug(raw_slug: str | None) -> str | None:
    if not raw_slug:
        return None
    slug = re.sub(r"[^a-z0-9-]+", "-", raw_slug.strip().lower()).strip("-")
    return slug or None


def ensure_project_id(supabase: Client, raw_slug: str | None) -> str | None:
    slug = _normalize_slug(raw_slug)
    if not slug:
        return None

    existing = (
        supabase.table("projects")
        .select("id")
        .eq("slug", slug)
        .limit(1)
        .execute()
    )
    if existing.data:
        return str(existing.data[0]["id"])

    name = slug.replace("-", " ").title()
    inserted = (
        supabase.table("projects")
        .upsert(
            {"slug": slug, "name": name, "status": "active"},
            on_conflict="slug",
        )
        .execute()
    )
    if inserted.data:
        return str(inserted.data[0]["id"])

    # Fallback select in case upsert did not return representation
    retry = supabase.table("projects").select("id").eq("slug", slug).limit(1).execute()
    return str(retry.data[0]["id"]) if retry.data else None


def transcribe_and_update_raw_source(
    supabase: Client,
    gemini: GeminiBrainClient,
    raw_source_id: str,
    audio_path: Path,
    caption: str | None = None,
) -> str:
    transcript = gemini.transcribe_audio(audio_path)
    combined = f"{caption.strip()}\n\n{transcript}".strip() if caption else transcript
    supabase.table("raw_sources").update({"content_text": combined}).eq(
        "id", raw_source_id
    ).execute()
    return combined


def extract_and_store(
    supabase: Client,
    gemini: GeminiBrainClient,
    text: str,
    raw_source_id: str | None,
    *,
    audio_path: str | None = None,
) -> ExtractionSummary:
    cleaned = text.strip()
    if not cleaned or len(cleaned) < 6:
        return ExtractionSummary()

    parsed = gemini.generate_structured(
        prompt=f"Mensaje a analizar:\n{cleaned}",
        schema=ExtractionPayload,
        system_instruction=_EXTRACTION_SYSTEM,
    )

    memories_saved = 0
    decisions_saved = 0
    essence_saved = 0

    for atom in parsed.memory_atoms:
        if not atom.content.strip():
            continue
        project_id = ensure_project_id(supabase, atom.project_slug)
        embedding = gemini.embed_text(atom.content, mode="document")
        supabase.table("memory_atoms").insert(
            {
                "project_id": project_id,
                "raw_source_id": raw_source_id,
                "atom_type": atom.category.strip() or "fact",
                "content": atom.content.strip(),
                "metadata": {
                    "category": atom.category.strip() or "fact",
                    "confidence": atom.confidence,
                },
                "embedding": embedding,
            }
        ).execute()
        memories_saved += 1

    for dec in parsed.decisions:
        if not dec.decision.strip():
            continue
        project_id = ensure_project_id(supabase, dec.project_slug)
        embed_source = f"{dec.title}: {dec.decision}. Motivo: {dec.rationale}"
        embedding = gemini.embed_text(embed_source, mode="document")
        supabase.table("decisions_log").insert(
            {
                "project_id": project_id,
                "raw_source_id": raw_source_id,
                "title": dec.title.strip(),
                "decision": dec.decision.strip(),
                "alternatives_rejected": [
                    alt.strip() for alt in dec.alternatives_rejected if alt.strip()
                ],
                "rationale": dec.rationale.strip(),
                "embedding": embedding,
            }
        ).execute()
        decisions_saved += 1

    for ess in parsed.essence:
        if not ess.content.strip():
            continue
        cleaned_ess = ess.content.strip()
        enc_text, is_enc = encrypt_vault_text(cleaned_ess)
        embedding = gemini.embed_text(cleaned_ess, mode="document")
        supabase.table("essence_vault").insert(
            {
                "raw_source_id": raw_source_id,
                "content": enc_text,
                "for_karina": ess.for_karina,
                "kind": "legacy_fact" if ess.for_karina else "reflection",
                "register": "karina" if ess.for_karina else "operativo",
                "source_label": "telegram",
                "is_encrypted": is_enc,
                "audio_path": audio_path,
                "embedding": embedding,
            }
        ).execute()
        essence_saved += 1

    return ExtractionSummary(
        memories_saved=memories_saved,
        decisions_saved=decisions_saved,
        essence_saved=essence_saved,
    )


def record_explicit_decision(
    supabase: Client,
    gemini: GeminiBrainClient,
    text: str,
    raw_source_id: str | None,
) -> SingleDecisionPayload:
    system = (
        "Extraé una única decisión estructurada del texto del usuario. "
        "Si no menciona alternativas descartadas explícitamente, devolvé lista vacía. "
        "Si no menciona motivo explícito, sintetizalo brevemente a partir del texto sin inventar."
    )
    parsed = gemini.generate_structured(
        prompt=f"Decisión a registrar:\n{text.strip()}",
        schema=SingleDecisionPayload,
        system_instruction=system,
    )
    project_id = ensure_project_id(supabase, parsed.project_slug)
    embed_source = f"{parsed.title}: {parsed.decision}. Motivo: {parsed.rationale}"
    embedding = gemini.embed_text(embed_source, mode="document")

    supabase.table("decisions_log").insert(
        {
            "project_id": project_id,
            "raw_source_id": raw_source_id,
            "title": parsed.title.strip(),
            "decision": parsed.decision.strip(),
            "alternatives_rejected": [
                alt.strip() for alt in parsed.alternatives_rejected if alt.strip()
            ],
            "rationale": parsed.rationale.strip(),
            "embedding": embedding,
        }
    ).execute()
    return parsed


def record_explicit_legacy(
    supabase: Client,
    gemini: GeminiBrainClient,
    content: str,
    raw_source_id: str | None,
    *,
    audio_path: str | None = None,
) -> None:
    cleaned = content.strip()
    enc_text, is_enc = encrypt_vault_text(cleaned)
    embedding = gemini.embed_text(cleaned, mode="document")
    supabase.table("essence_vault").insert(
        {
            "raw_source_id": raw_source_id,
            "content": enc_text,
            "for_karina": True,
            "kind": "legacy_fact",
            "register": "karina",
            "source_label": "telegram_legacy",
            "is_encrypted": is_enc,
            "audio_path": audio_path,
            "embedding": embedding,
        }
    ).execute()
