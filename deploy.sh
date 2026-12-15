#!/usr/bin/env bash
set -euo pipefail

# Script de despliegue y actualización para BakuBoy-Sensei (Raspberry Pi 5 / Linux)
# Uso:
#   ./deploy.sh             -> despliega/actualiza (activa Ollama automáticamente si OLLAMA_URL usa http://ollama:11434)
#   ./deploy.sh --local-ai  -> fuerza el despliegue con el contenedor local de Ollama y descarga los modelos
#   ./deploy.sh --no-pull   -> omite git pull

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# Evitar timeouts de 60s en docker-compose v1 al extraer/crear imágenes grandes en Raspberry Pi
export COMPOSE_HTTP_TIMEOUT=300
export DOCKER_CLIENT_TIMEOUT=300

DO_PULL=1
FORCE_LOCAL_AI=0

for arg in "$@"; do
  case "$arg" in
    --no-pull) DO_PULL=0 ;;
    --local-ai) FORCE_LOCAL_AI=1 ;;
    -h|--help)
      echo "Uso: ./deploy.sh [--local-ai] [--no-pull]"
      exit 0
      ;;
    *)
      echo "[Error] Opción desconocida: $arg"
      exit 1
      ;;
  esac
done

# 1. Comprobar Docker y Compose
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

# 2. Actualizar código desde Git si aplica
if [[ "$DO_PULL" -eq 1 && -d ".git" ]]; then
  echo "[1/4] Actualizando repositorio desde Git..."
  git pull --ff-only || echo "[Aviso] No se pudo hacer git pull automático; continuando con los archivos locales."
else
  echo "[1/4] Omitiendo git pull."
fi

# 3. Comprobar archivo .env
if [[ ! -f ".env" ]]; then
  echo "[2/4] No existe .env. Creando copia desde .env.example..."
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
OLLAMA_URL="$(get_env OLLAMA_URL)"
OLLAMA_VISION_MODEL="$(get_env OLLAMA_VISION_MODEL qwen2.5vl:3b)"
OLLAMA_TEXT_MODEL="$(get_env OLLAMA_TEXT_MODEL qwen2.5:3b)"

if [[ -z "$BOT_TOKEN" || "$BOT_TOKEN" == "123456789:ABCdefGHIjklMNOpqrsTUVwxyz" ]]; then
  echo "[Error] Configura un TELEGRAM_BOT_TOKEN válido en .env antes de desplegar."
  exit 1
fi
if [[ -z "$USER_ID" || "$USER_ID" == "123456789" ]]; then
  echo "[Error] Configura tu ALLOWED_USER_ID real en .env antes de desplegar."
  exit 1
fi

mkdir -p data/receipts

# 4. Construir y levantar contenedores
USE_LOCAL_AI="$FORCE_LOCAL_AI"
if [[ "$OLLAMA_URL" == *"http://ollama:"* ]]; then
  USE_LOCAL_AI=1
fi

if [[ "$USE_LOCAL_AI" -eq 1 ]]; then
  echo "[3/4] Construyendo y levantando Bot + Web + Ollama local..."
  "${COMPOSE[@]}" --profile local-ai up -d --build

  echo "[4/4] Comprobando modelos en Ollama local..."
  sleep 3
  for model in "$OLLAMA_VISION_MODEL" "$OLLAMA_TEXT_MODEL"; do
    if [[ -n "$model" ]]; then
      echo "  -> Verificando modelo: $model"
      docker exec bakuboy-ollama ollama pull "$model"
    fi
  done
else
  echo "[3/4] Construyendo y levantando Bot + Web..."
  "${COMPOSE[@]}" up -d --build
  echo "[4/4] Despliegue sin Ollama local completado."
fi

echo ""
echo "Estado de los contenedores:"
"${COMPOSE[@]}" ps

LOCAL_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || echo 'localhost')"
echo ""
echo "Despliegue completado."
echo "Dashboard Web: http://${LOCAL_IP}:${WEB_PORT}"
echo "Ver logs en vivo: ${COMPOSE[*]} logs -f"
