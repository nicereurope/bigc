from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BRAIN_DIR = Path(__file__).resolve().parents[2] / "brain"


@dataclass(frozen=True)
class LoadedBrainFile:
    relative_path: str
    size_bytes: int


def is_layer2_rag_enabled() -> bool:
    raw = (os.getenv("ENABLE_LAYER2_RAG") or "false").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _ordered_layer1_files(brain_dir: Path) -> list[Path]:
    layer1_dir = brain_dir / "layer1"
    if not layer1_dir.exists():
        return []
    return sorted(
        (p for p in layer1_dir.iterdir() if p.is_file() and p.suffix.lower() == ".md"),
        key=lambda p: p.name,
    )


def inspect_brain_files(
    *,
    brain_dir: Path = DEFAULT_BRAIN_DIR,
    mode: str = "operativo",
) -> list[LoadedBrainFile]:
    files: list[LoadedBrainFile] = []
    sys_prompt = brain_dir / "SYSTEM_PROMPT.md"
    if sys_prompt.exists():
        files.append(
            LoadedBrainFile("SYSTEM_PROMPT.md", sys_prompt.stat().st_size)
        )
    for path in _ordered_layer1_files(brain_dir):
        files.append(
            LoadedBrainFile(f"layer1/{path.name}", path.stat().st_size)
        )
    voice_style = brain_dir / "layer2" / "voice_style.md"
    if mode == "operativo" and voice_style.exists():
        files.append(
            LoadedBrainFile("layer2/voice_style.md", voice_style.stat().st_size)
        )
    return files


def build_system_prompt(
    mode: str = "operativo",
    *,
    brain_dir: Path = DEFAULT_BRAIN_DIR,
) -> str:
    """Load SYSTEM_PROMPT.md + ordered Layer 1 Markdown files (+ optional style-only Layer 2)."""
    parts: list[str] = []

    sys_prompt = brain_dir / "SYSTEM_PROMPT.md"
    if not sys_prompt.exists():
        raise FileNotFoundError(f"Missing required system prompt: {sys_prompt}")
    parts.append(sys_prompt.read_text(encoding="utf-8").strip())

    layer1_files = _ordered_layer1_files(brain_dir)
    if not layer1_files:
        raise FileNotFoundError(f"No Layer 1 Markdown files found in: {brain_dir / 'layer1'}")

    for path in layer1_files:
        content = path.read_text(encoding="utf-8").strip()
        parts.append(f"=== CAPA 1: {path.name} ===\n{content}")

    voice_style = brain_dir / "layer2" / "voice_style.md"
    if mode == "operativo" and voice_style.exists():
        style_content = voice_style.read_text(encoding="utf-8").strip()
        parts.append(
            "=== CAPA 2 (SOLO ESTILO — NUNCA SOBRESCRIBE CAPA 1): voice_style.md ===\n"
            f"{style_content}"
        )

    return "\n\n".join(parts)
