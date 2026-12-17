from __future__ import annotations

import argparse
import os
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv


class VaultCryptoError(RuntimeError):
    """Raised when VAULT_MASTER_KEY is missing, invalid, or decryption fails (fail-closed)."""


def _load_env() -> None:
    env_path = Path(__file__).resolve().parents[2] / ".env.local"
    load_dotenv(env_path if env_path.exists() else ".env.local", override=False)


def _get_fernet() -> Fernet:
    _load_env()
    raw_key = (os.getenv("VAULT_MASTER_KEY") or "").strip()
    if not raw_key:
        raise VaultCryptoError(
            "VAULT_MASTER_KEY no está definida en .env.local. "
            "Generala con: python -m src.brain.crypto --generate-key"
        )
    try:
        return Fernet(raw_key.encode("utf-8"))
    except Exception as exc:
        raise VaultCryptoError(
            "VAULT_MASTER_KEY tiene un formato inválido (debe ser una clave Fernet base64 de 32 bytes)."
        ) from exc


def encrypt_vault_text(plaintext: str) -> tuple[str, bool]:
    """Encrypt plaintext for essence_vault. Fails closed if VAULT_MASTER_KEY is missing/invalid."""
    fernet = _get_fernet()
    token = fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return token, True


def decrypt_vault_text(stored_text: str | None, is_encrypted: bool) -> str:
    """Decrypt essence_vault content in memory when is_encrypted is True."""
    if not stored_text:
        return ""
    if not is_encrypted:
        return stored_text
    fernet = _get_fernet()
    try:
        return fernet.decrypt(stored_text.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise VaultCryptoError(
            "No se pudo descifrar el contenido de essence_vault: VAULT_MASTER_KEY incorrecta o dato corrupto."
        ) from exc


def generate_key() -> str:
    return Fernet.generate_key().decode("utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Utilidad de cifrado Fernet para essence_vault (dearbigC TWIN)."
    )
    parser.add_argument(
        "--generate-key",
        action="store_true",
        help="Genera e imprime una clave VAULT_MASTER_KEY válida para .env.local",
    )
    args = parser.parse_args()
    if args.generate_key:
        print(generate_key())
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
