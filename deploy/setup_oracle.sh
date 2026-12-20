#!/usr/bin/env bash
# ==============================================================================
# Meta Growth Suite — Aprovisionamiento idempotente para Ubuntu Server ARM64
# (Oracle Cloud Always Free, costo $0)
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="${APP_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
VENV_DIR="${APP_DIR}/.venv"

ARCH="$(uname -m)"
echo "[setup] Directorio de la app: ${APP_DIR}"
echo "[setup] Arquitectura detectada: ${ARCH}"
if [[ "${ARCH}" != "aarch64" && "${ARCH}" != "arm64" ]]; then
  echo "[setup] Aviso: este script está optimizado para ARM64 (aarch64), continuando en ${ARCH}."
fi

if [[ "${EUID}" -eq 0 ]]; then
  SUDO=""
else
  SUDO="sudo"
fi

echo "[setup] Instalando paquetes base del sistema (python3, python3-venv, ffmpeg, sqlite3)..."
${SUDO} apt-get update -y
${SUDO} DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
  python3 \
  python3-venv \
  python3-pip \
  ffmpeg \
  sqlite3

echo "[setup] Creando/verificando entorno virtual en ${VENV_DIR}..."
if [[ ! -d "${VENV_DIR}" ]]; then
  python3 -m venv "${VENV_DIR}"
fi

echo "[setup] Actualizando pip e instalando meta-growth-suite en modo editable..."
"${VENV_DIR}/bin/pip" install --upgrade pip
"${VENV_DIR}/bin/pip" install -e "${APP_DIR}"

echo "[setup] Creando directorios persistentes data/ y backups/..."
mkdir -p "${APP_DIR}/data" "${APP_DIR}/backups"

if [[ -f "${APP_DIR}/.env" ]]; then
  echo "[setup] Aplicando permisos seguros (600) a ${APP_DIR}/.env..."
  chmod 600 "${APP_DIR}/.env"
else
  echo "[setup] Recordatorio: copia ${APP_DIR}/.env.example a ${APP_DIR}/.env y protege con chmod 600 .env."
fi

echo "[setup] Ejecutando verificación offline e inicializando SQLite WAL..."
(cd "${APP_DIR}" && "${VENV_DIR}/bin/cli" check --offline || true)

cat <<EOF

[setup] Aprovisionamiento completado.
Siguientes pasos para activar los timers systemd:
  1. Ajusta User/WorkingDirectory en deploy/systemd/*.service si no usas /home/ubuntu/meta-growth-suite.
  2. sudo cp ${APP_DIR}/deploy/systemd/meta-growth-* /etc/systemd/system/
  3. sudo systemctl daemon-reload
  4. sudo systemctl enable --now meta-growth-monitor.timer meta-growth-backup.timer
  5. systemctl list-timers 'meta-growth-*'
EOF
