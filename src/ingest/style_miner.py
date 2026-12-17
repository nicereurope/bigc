from __future__ import annotations

import argparse
import logging
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from src.brain.crypto import encrypt_vault_text
from src.brain.gemini_client import GeminiBrainClient
from src.ingest.pipeline import collect_conversations, load_data_dir, load_supabase_client
from src.ingest.privacy_gate import PrivacyGate

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

STYLE_PROFILE_PATH = Path(__file__).resolve().parents[2] / "soul" / "STYLE_PROFILE.md"


class RegisterStyleResult(BaseModel):
    patterns_markdown: str = Field(
        description="Sección Markdown concisa con patrones reales de voz, léxico, largo de frases y muletillas."
    )
    samples: list[str] = Field(
        default_factory=list,
        description="Entre 15 y 25 muestras cortas reales y representativas de cómo escribe Claudio en este registro.",
    )


def _extract_speaker_utterances(
    convs,
    speakers: set[str],
    after: datetime | None,
) -> dict[str, list[str]]:
    by_register: dict[str, list[str]] = defaultdict(list)
    gate = PrivacyGate(strict_local=False)

    for conv in convs:
        if after is not None and conv.occurred_at < after:
            continue

        decision = gate.inspect(conv.render_text())
        if decision.action == "QUARANTINE":
            continue

        # Re-inspect individual speaker lines cleanly so no secrets leak into style samples
        for msg in conv.messages:
            speaker_norm = (msg.sender or msg.role or "").strip().lower()
            is_target = speaker_norm in speakers or (
                conv.source_app != "whatsapp" and msg.role == "user"
            )
            if not is_target:
                continue
            line_decision = gate.inspect(msg.text)
            if line_decision.action == "QUARANTINE":
                continue
            cleaned = " ".join(line_decision.sanitized_text.strip().split())
            if 12 <= len(cleaned) <= 280:
                by_register[conv.register].append(cleaned)

    return by_register


def run_style_miner(
    *,
    source: str = "all",
    subdir: str | None = None,
    after: datetime | None = None,
    speaker_csv: str = "Claudio,Clau,dearbigC",
    dry_run: bool = False,
) -> None:
    data_dir = load_data_dir()
    convs = collect_conversations(data_dir, source=source, subdir=subdir)
    speakers = {s.strip().lower() for s in speaker_csv.split(",") if s.strip()}

    by_register = _extract_speaker_utterances(convs, speakers, after)
    if not by_register:
        print("No se encontraron mensajes seguros del hablante para minar estilo.")
        return

    gemini = GeminiBrainClient()
    supabase = None if dry_run else load_supabase_client()

    sections: list[str] = [
        "# STYLE_PROFILE.md — Patrones de voz reales de Claudio",
        "",
        f"> Generado localmente el {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}. No subir a GitHub.",
        "",
    ]

    for register in ("operativo", "social", "karina"):
        utterances = by_register.get(register, [])
        if not utterances:
            continue

        sample_pool = "\n".join(f"- {u}" for u in utterances[:180])
        prompt = (
            f"Analizá estas frases reales de Claudio en el registro '{register}'.\n"
            "1) Resumí en Markdown concreto sus patrones reales de voz (muletillas, puntuación, voseo, ritmo, apertura/cierre, humor/afecto).\n"
            "2) Seleccioná entre 15 y 25 muestras cortas literales (sin inventar ni corregir ortografía) representativas de este registro.\n\n"
            f"Frases:\n{sample_pool}"
        )
        result = gemini.generate_structured(
            prompt=prompt,
            schema=RegisterStyleResult,
            system_instruction="Sos un analista lingüístico. Conservá literalmente el español argentino de Claudio.",
        )

        selected_samples = [s.strip() for s in result.samples if s.strip()][:25]
        sections.append(f"## Registro: {register}")
        sections.append(result.patterns_markdown.strip())
        sections.append("")

        if dry_run:
            print(f"\n[DRY-RUN] Registro '{register}': {len(utterances)} frases seguras -> {len(selected_samples)} muestras")
            print(result.patterns_markdown[:400])
            for sample in selected_samples[:3]:
                print(f"  • {sample}")
            continue

        assert supabase is not None
        for sample in selected_samples:
            enc_text, is_enc = encrypt_vault_text(sample)
            supabase.table("essence_vault").insert(
                {
                    "content": enc_text,
                    "for_karina": register == "karina",
                    "kind": "style_sample",
                    "register": register,
                    "source_label": "style_miner",
                    "is_encrypted": is_enc,
                }
            ).execute()

    if not dry_run:
        STYLE_PROFILE_PATH.write_text("\n".join(sections).strip() + "\n", encoding="utf-8")
        print(f"STYLE_PROFILE.md generado en: {STYLE_PROFILE_PATH}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Minero de estilo de voz para dearbigC TWIN."
    )
    parser.add_argument("--source", choices=["ai_chats", "whatsapp", "all"], default="all")
    parser.add_argument("--subdir", default=None)
    parser.add_argument("--after", default=None, help="YYYY-MM-DD")
    parser.add_argument("--speaker", default="Claudio,Clau,dearbigC")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    after_dt = (
        datetime.strptime(args.after.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if args.after
        else None
    )
    run_style_miner(
        source=args.source,
        subdir=args.subdir,
        after=after_dt,
        speaker_csv=args.speaker,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
