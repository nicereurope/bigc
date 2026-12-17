from __future__ import annotations

import argparse
import logging
from datetime import datetime, timezone

from src.ingest.pipeline import run_ingest

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)


def parse_after_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.strptime(raw.strip(), "%Y-%m-%d")
    return dt.replace(tzinfo=timezone.utc)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="CLI de ingesta masiva blindada para dearbigC TWIN."
    )
    parser.add_argument(
        "--source",
        choices=["ai_chats", "whatsapp", "all"],
        default="all",
        help="Fuente a procesar.",
    )
    parser.add_argument(
        "--subdir",
        default=None,
        help="Subcarpeta específica (ej: karina, social, notas).",
    )
    parser.add_argument(
        "--after",
        default=None,
        help="Corte temporal inclusive YYYY-MM-DD.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Máximo de bloques a procesar.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simula sin escribir en Supabase, private_local ni mover archivos.",
    )
    parser.add_argument(
        "--strict-local",
        action="store_true",
        help="Aborta si Ollama local no está configurado o no responde.",
    )
    parser.add_argument(
        "--move-processed",
        action="store_true",
        help="Mueve archivos procesados a $DATA_DIR/processed/YYYY-MM-DD/ (solo fuera de dry-run).",
    )
    args = parser.parse_args()

    stats = run_ingest(
        source=args.source,
        subdir=args.subdir,
        after=parse_after_date(args.after),
        limit=args.limit,
        dry_run=args.dry_run,
        strict_local=args.strict_local,
        move_processed=args.move_processed,
    )

    print("\n--- RESUMEN DE INGESTA ---")
    print(f"Escaneados: {stats.total_scanned} | Saltados por fecha: {stats.skipped_cutoff} | Ya existentes: {stats.skipped_existing}")
    print(f"ALLOW: {stats.allowed} | REDACTED: {stats.redacted} | QUARANTINE: {stats.quarantined} | Sin señal: {stats.no_signal}")
    if stats.redaction_counts:
        print(f"Secretos redactados: {stats.redaction_counts}")
    if not args.dry_run:
        print(
            f"Insertados -> átomos: {stats.atoms_inserted}, decisiones: {stats.decisions_inserted}, "
            f"essence: {stats.essence_inserted} | Archivos movidos: {stats.files_moved}"
        )


if __name__ == "__main__":
    main()
