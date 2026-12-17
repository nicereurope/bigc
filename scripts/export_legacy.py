from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from supabase import create_client

from src.brain.crypto import decrypt_vault_text


def export_legacy(env_file: Path, output_path: Path) -> int:
    if env_file.exists():
        load_dotenv(env_file, override=False)

    url = os.getenv("SUPABASE_URL") or os.getenv("NEXT_PUBLIC_SUPABASE_URL")
    key = (
        os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_SECRET_KEY")
        or os.getenv("NEXT_SERVICE_ROLE_KEY")
    )
    if not url or not key:
        raise RuntimeError("Faltan SUPABASE_URL o SUPABASE_SERVICE_ROLE_KEY en .env.local")

    supabase = create_client(url, key)
    res = (
        supabase.table("essence_vault")
        .select("id, created_at, kind, source_label, audio_path, content, is_encrypted")
        .eq("for_karina", True)
        .neq("kind", "style_sample")
        .order("created_at", desc=False)
        .execute()
    )
    rows = list(res.data or [])

    lines: list[str] = [
        "# Bóveda de Legado — Para Karina",
        "",
        f"> Exportado el {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}. Total de registros: {len(rows)}.",
        "",
    ]

    if not rows:
        lines.append("Todavía no hay registros marcados con `for_karina = true`.")
    else:
        for idx, row in enumerate(rows, start=1):
            date_str = str(row.get("created_at", ""))[:19].replace("T", " ")
            kind = row.get("kind") or "legacy_fact"
            source = row.get("source_label") or "desconocido"
            text = decrypt_vault_text(row.get("content"), bool(row.get("is_encrypted")))
            lines.append(f"## {idx}. [{date_str}] ({kind} · {source})")
            if row.get("audio_path"):
                lines.append(f"- **Audio original:** `{row['audio_path']}`")
            lines.append("")
            lines.append(text.strip())
            lines.append("")
            lines.append("---")
            lines.append("")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")
    os.chmod(output_path, 0o600)
    return len(rows)


def main() -> None:
    project_root = Path(__file__).resolve().parents[1]
    default_env = project_root / ".env.local"
    default_out = project_root / f"LEGADO_KARINA_{datetime.now(timezone.utc):%Y-%m-%d}.md"

    parser = argparse.ArgumentParser(
        description="Exporta y descifra los registros de legado para Karina a un Markdown legible."
    )
    parser.add_argument("--env-file", type=Path, default=default_env)
    parser.add_argument("--out", type=Path, default=default_out)
    args = parser.parse_args()

    count = export_legacy(args.env_file, args.out)
    print(f"Exportados {count} registros a: {args.out}")


if __name__ == "__main__":
    main()
