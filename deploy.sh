#!/usr/bin/env bash
set -euo pipefail

# Script de despliegue y actualización para BakuBoy-Sensei (Raspberry Pi 5 / Linux)
# Uso:
#   ./deploy.sh             -> actualiza desde Git y despliega Bot + Web
#   ./deploy.sh --no-pull   -> despliega sin hacer git pull

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

export COMPOSE_HTTP_TIMEOUT=300
export DOCKER_CLIENT_TIMEOUT=300

DO_PULL=1

for arg in "$@"; do
  case "$arg" in
    --no-pull) DO_PULL=0 ;;
    -h|--help)
      echo "Uso: ./deploy.sh [--no-pull]"
      exit 0
      ;;
    *)
      echo "[Error] Opción desconocida: $arg"
      exit 1
      ;;
  esac
done

if ! command -v docker >/dev/null 2>&1; then
  echo "[Error] Docker no está instalado. Instálalo con: curl -fsSL https://get.docker.com | sh"
  exit 1
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  echo "[Error] No se encontró 'docker compose' ni 'docker-compose'."
  exit 1
fi

if [[ "$DO_PULL" -eq 1 && -d ".git" ]]; then
  echo "[1/3] Actualizando repositorio desde Git..."
  git pull --ff-only || echo "[Aviso] No se pudo hacer git pull automático; continuando con los archivos locales."
else
  echo "[1/3] Omitiendo git pull."
fi

if [[ ! -f ".env" ]]; then
  echo "[2/3] No existe .env. Creando copia desde .env.example..."
  cp .env.example .env
  echo "Rellena TELEGRAM_BOT_TOKEN y ALLOWED_USER_ID en .env y vuelve a ejecutar ./deploy.sh"
  exit 1
fi

get_env() {
  local key="$1"
  local default="${2:-}"
  local val
  val="$(grep -E "^${key}=" .env | tail -n 1 | cut -d '=' -f 2- | sed 's/[[:space:]]*#.*$//' | tr -d '\r' | xargs || true)"
  echo "${val:-$default}"
}

BOT_TOKEN="$(get_env TELEGRAM_BOT_TOKEN)"
USER_ID="$(get_env ALLOWED_USER_ID)"
WEB_PORT="$(get_env WEB_PORT 8080)"

if [[ -z "$BOT_TOKEN" || "$BOT_TOKEN" == "123456789:ABCdefGHIjklMNOpqrsTUVwxyz" ]]; then
  echo "[Error] Configura un TELEGRAM_BOT_TOKEN válido en .env antes de desplegar."
  exit 1
fi
if [[ -z "$USER_ID" || "$USER_ID" == "123456789" ]]; then
  echo "[Error] Configura tu ALLOWED_USER_ID real en .env antes de desplegar."
  exit 1
fi

mkdir -p data/receipts

echo "[3/3] Construyendo y levantando Bot + Web..."
"${COMPOSE[@]}" up -d --build

echo ""
echo "Estado de los contenedores:"
"${COMPOSE[@]}" ps

LOCAL_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || echo 'localhost')"
echo ""
echo "Despliegue completado."
echo "Dashboard Web: http://${LOCAL_IP}:${WEB_PORT}"
echo "Ver logs en vivo: ${COMPOSE[*]} logs -f"
