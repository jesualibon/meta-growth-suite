#!/usr/bin/env bash
# ==============================================================================
# Growth Suite — Aprovisionamiento idempotente para Ubuntu Server en Azure
# Compatible con cuotas gratuitas ARM64 (B2pts v2) y x86_64 (B1s).
# No crea ni modifica credenciales ni archivos .env existentes.
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-$(cd "${SCRIPT_DIR}/../.." && pwd)}"
VENV_DIR="${APP_DIR}/.venv"

ARCH="$(uname -m)"
echo "[azure-setup] Directorio de la app: ${APP_DIR}"
echo "[azure-setup] Arquitectura detectada: ${ARCH}"

if [[ "${EUID}" -eq 0 ]]; then
  SUDO=""
else
  SUDO="sudo"
fi

echo "[azure-setup] Instalando paquetes base (python3, python3-venv, python3-pip, ffmpeg, sqlite3)..."
${SUDO} apt-get update -y
${SUDO} DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3 \
  python3-venv \
  python3-pip \
  ffmpeg \
  sqlite3

echo "[azure-setup] Creando/verificando entorno virtual en ${VENV_DIR}..."
if [[ ! -d "${VENV_DIR}" ]]; then
  python3 -m venv "${VENV_DIR}"
fi

echo "[azure-setup] Instalando dependencias en modo editable..."
"${VENV_DIR}/bin/pip" install --upgrade pip
"${VENV_DIR}/bin/pip" install -e "${APP_DIR}"

echo "[azure-setup] Preparando directorios persistentes data/ y backups/..."
mkdir -p "${APP_DIR}/data" "${APP_DIR}/backups"

if [[ -f "${APP_DIR}/.env" ]]; then
  echo "[azure-setup] Protegiendo permisos de ${APP_DIR}/.env (chmod 600)..."
  chmod 600 "${APP_DIR}/.env"
else
  echo "[azure-setup] Aviso: copia .env por scp o desde .env.example y aplica chmod 600 .env."
fi

echo "[azure-setup] Verificando configuración offline..."
(cd "${APP_DIR}" && "${VENV_DIR}/bin/cli" check --offline || true)

cat <<EOF

[azure-setup] Aprovisionamiento completado.
Consulta docs/AZURE_DEPLOY.md para:
  1. Transferir .env y data/meta_growth.db por scp (nunca por Git).
  2. Definir WEB_AUTH_USERNAME y WEB_AUTH_PASSWORD antes de exponer el panel.
  3. Instalar deploy/azure/growth-suite-web.service.example.
  4. Configurar Cloudflare Tunnel (recomendado) o Caddy.
EOF
