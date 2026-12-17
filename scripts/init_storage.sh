#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${PROJECT_ROOT}/.env.local"

if [[ $# -ge 1 && -n "${1}" ]]; then
  DATA_DIR="${1}"
elif [[ -z "${DATA_DIR:-}" && -f "${ENV_FILE}" ]]; then
  ENV_DATA_DIR="$(grep -E '^DATA_DIR=' "${ENV_FILE}" | tail -n 1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
  DATA_DIR="${ENV_DATA_DIR:-/media/dearbigc/DATOS/bigC}"
else
  DATA_DIR="${DATA_DIR:-/media/dearbigc/DATOS/bigC}"
fi

DIRS=(
  "inbox/ai_chats"
  "inbox/whatsapp/karina"
  "inbox/whatsapp/social"
  "inbox/whatsapp/notas"
  "inbox/mail"
  "inbox/docs"
  "processed"
  "vault/audio"
  "vault/private_local"
  "backups"
)

for rel in "${DIRS[@]}"; do
  mkdir -p "${DATA_DIR}/${rel}"
done

chmod 700 "${DATA_DIR}/vault/private_local"

echo "Storage initialized at: ${DATA_DIR}"
