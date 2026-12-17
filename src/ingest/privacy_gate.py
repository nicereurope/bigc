from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv

PrivacyAction = Literal["ALLOW", "REDACTED", "QUARANTINE"]

DEFAULT_RULES_PATH = Path(__file__).resolve().parents[2] / "config" / "privacy_rules.yaml"


class StrictLocalError(RuntimeError):
    """Raised when --strict-local is enabled and Ollama is unconfigured or unreachable."""


@dataclass(frozen=True)
class PrivacyDecision:
    action: PrivacyAction
    sanitized_text: str
    redactions: dict[str, int] = field(default_factory=dict)
    quarantine_category: str | None = None
    quarantine_reason: str | None = None

    @property
    def privacy_status(self) -> str:
        if self.action == "QUARANTINE":
            return "quarantined_local"
        if self.action == "REDACTED":
            return "redacted"
        return "allowed"

    @property
    def total_redactions(self) -> int:
        return sum(self.redactions.values())


def _luhn_valid(digits: str) -> bool:
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        n = int(ch)
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _redact_credit_cards(text: str) -> tuple[str, int]:
    pattern = re.compile(r"\b(?:\d[ -]*?){13,19}\b")
    count = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal count
        digits = re.sub(r"[ -]", "", match.group(0))
        if _luhn_valid(digits):
            count += 1
            return "[REDACTED_CREDIT_CARD]"
        return match.group(0)

    return pattern.sub(_repl, text), count


_REDACTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GEMINI_KEY", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("OPENAI_KEY", re.compile(r"\bsk-(?:proj-)?[0-9A-Za-z_-]{20,}\b")),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:gh[pousr]_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,})\b"),
    ),
    ("AWS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "JWT",
        re.compile(r"\beyJ[0-9A-Za-z_-]{10,}\.[0-9A-Za-z_-]{10,}\.[0-9A-Za-z_-]{10,}\b"),
    ),
    (
        "PASSWORD",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|contraseña|clave)\s*[:=]\s*[^\s,;\"']{4,}"
        ),
    ),
    (
        "SEED_PHRASE",
        re.compile(
            r"(?i)\b(?:seed(?:\s+phrase)?|mnemonic|frase\s+semilla|recovery\s+phrase)\s*[:=\-]?\s*(?:[a-z]{3,10}\s+){11,23}[a-z]{3,10}\b"
        ),
    ),
    ("CBU_CVU", re.compile(r"\b\d{22}\b")),
    (
        "BANK_ALIAS",
        re.compile(
            r"(?i)\b(?:cbu|cvu|alias(?:\s+bancario)?)\s*[:=]\s*[A-Za-z0-9._-]{6,30}\b"
        ),
    ),
]


class PrivacyGate:
    """Two-stage offline privacy filter (deterministic redaction/rules + optional local Ollama)."""

    def __init__(
        self,
        *,
        rules_path: Path = DEFAULT_RULES_PATH,
        strict_local: bool = False,
        ollama_timeout: float = 30.0,
    ) -> None:
        env_path = Path(__file__).resolve().parents[2] / ".env.local"
        load_dotenv(env_path if env_path.exists() else ".env.local", override=False)

        self.strict_local = strict_local
        self.ollama_timeout = ollama_timeout
        self.ollama_url = (os.getenv("OLLAMA_URL") or "").strip().rstrip("/")
        self.ollama_model = (os.getenv("OLLAMA_MODEL") or "").strip()

        self.quarantine_keywords: list[str] = []
        self.quarantine_regexes: list[re.Pattern[str]] = []
        self._load_rules(rules_path)

    def _load_rules(self, rules_path: Path) -> None:
        if not rules_path.exists():
            return
        data = yaml.safe_load(rules_path.read_text(encoding="utf-8")) or {}
        for kw in data.get("quarantine_keywords") or []:
            kw_str = str(kw).strip().lower()
            if kw_str:
                self.quarantine_keywords.append(kw_str)
        for rx in data.get("quarantine_regexes") or []:
            rx_str = str(rx).strip()
            if rx_str:
                self.quarantine_regexes.append(re.compile(rx_str, re.IGNORECASE))

    def _stage1_redact_and_rules(
        self, text: str
    ) -> tuple[str, dict[str, int], tuple[str, str] | None]:
        redactions: dict[str, int] = {}
        current = text

        for label, pattern in _REDACTION_PATTERNS:
            current, n = pattern.subn(f"[REDACTED_{label}]", current)
            if n:
                redactions[label] = redactions.get(label, 0) + n

        current, cc_count = _redact_credit_cards(current)
        if cc_count:
            redactions["CREDIT_CARD"] = redactions.get("CREDIT_CARD", 0) + cc_count

        lowered = current.lower()
        for kw in self.quarantine_keywords:
            if kw in lowered:
                return current, redactions, ("custom_rule_keyword", f"Coincidencia con regla local ({kw})")

        for rx in self.quarantine_regexes:
            if rx.search(current):
                return current, redactions, ("custom_rule_regex", f"Coincidencia con regex local ({rx.pattern})")

        return current, redactions, None

    def _stage2_ollama(self, redacted_text: str) -> tuple[str, str, str] | None:
        if not self.ollama_url or not self.ollama_model:
            if self.strict_local:
                raise StrictLocalError(
                    "--strict-local activo, pero OLLAMA_URL y/o OLLAMA_MODEL no están definidos en .env.local."
                )
            return None

        prompt = (
            "Sos un clasificador de privacidad offline. Analizá el texto y devolvé SOLO un JSON válido "
            'con las claves: {"action": "ALLOW" | "QUARANTINE", "category": string, "reason": string}.\n'
            "Marcá QUARANTINE únicamente si el texto contiene intimidad sexual explícita, secretos graves de terceros, "
            "o material altamente sensible (médico/legal crítico). Para charla cotidiana, trabajo, ideas o afecto normal, marcá ALLOW.\n\n"
            f"Texto:\n{redacted_text[:4000]}"
        )
        payload = json.dumps(
            {
                "model": self.ollama_model,
                "prompt": prompt,
                "format": "json",
                "stream": False,
                "options": {"temperature": 0.0},
            }
        ).encode("utf-8")

        req = urllib.request.Request(
            f"{self.ollama_url}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.ollama_timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            if self.strict_local:
                raise StrictLocalError(
                    f"--strict-local activo y Ollama no respondió en {self.ollama_url}: {exc}"
                ) from exc
            return None

        raw_response = (body.get("response") or "").strip()
        try:
            parsed = json.loads(raw_response)
        except json.JSONDecodeError as exc:
            if self.strict_local:
                raise StrictLocalError(
                    f"--strict-local activo y Ollama devolvió JSON inválido: {raw_response[:120]}"
                ) from exc
            return None

        action = str(parsed.get("action", "ALLOW")).upper()
        category = str(parsed.get("category", "ollama_sensitive"))
        reason = str(parsed.get("reason", ""))
        return action, category, reason

    def inspect(self, text: str) -> PrivacyDecision:
        sanitized, redactions, rule_hit = self._stage1_redact_and_rules(text)
        if rule_hit is not None:
            cat, reason = rule_hit
            return PrivacyDecision(
                action="QUARANTINE",
                sanitized_text=sanitized,
                redactions=redactions,
                quarantine_category=cat,
                quarantine_reason=reason,
            )

        ollama_res = self._stage2_ollama(sanitized)
        if ollama_res is not None:
            action, category, reason = ollama_res
            if action == "QUARANTINE":
                return PrivacyDecision(
                    action="QUARANTINE",
                    sanitized_text=sanitized,
                    redactions=redactions,
                    quarantine_category=category,
                    quarantine_reason=reason,
                )

        final_action: PrivacyAction = "REDACTED" if redactions else "ALLOW"
        return PrivacyDecision(
            action=final_action,
            sanitized_text=sanitized,
            redactions=redactions,
        )


def save_quarantined_local(
    data_dir: Path,
    *,
    content_hash: str,
    occurred_at: datetime,
    source_type: str,
    source_uri: str,
    raw_text: str,
    decision: PrivacyDecision,
) -> Path:
    """Persist quarantined content ONLY locally with 0600 permissions."""
    private_root = data_dir / "vault" / "private_local"
    private_root.mkdir(parents=True, exist_ok=True)
    os.chmod(private_root, 0o700)

    month_dir = private_root / f"{occurred_at:%Y-%m}"
    month_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(month_dir, 0o700)

    target = month_dir / f"{occurred_at:%Y%m%dT%H%M%S}_{content_hash[:12]}.json"
    record: dict[str, Any] = {
        "content_hash": content_hash,
        "source_type": source_type,
        "source_uri": source_uri,
        "occurred_at": occurred_at.isoformat(),
        "category": decision.quarantine_category,
        "reason": decision.quarantine_reason,
        "redactions": decision.redactions,
        "text": raw_text,
    }
    target.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(target, 0o600)
    return target
