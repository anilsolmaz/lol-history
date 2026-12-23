#!/usr/bin/env bash
set -euo pipefail

# Idempotent deployment script for Ubuntu EC2 (supports Docker or native venv + systemd)
# Usage: ./deploy/deploy.sh [docker|systemd]

MODE="${1:-docker}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

cd "$APP_DIR"

if [[ ! -f .env ]]; then
  echo "ERROR: .env file not found in $APP_DIR"
  echo "Copy .env.example to .env and fill RIOT_API_KEY before deploying:"
  echo "  cp .env.example .env && chmod 600 .env"
  exit 1
fi

mkdir -p data

if [[ "$MODE" == "docker" ]]; then
  echo "Deploying with Docker Compose..."
  docker compose up -d --build
  docker compose ps
elif [[ "$MODE" == "systemd" ]]; then
  echo "Deploying with Python venv + systemd..."
  if [[ ! -d .venv ]]; then
    python3 -m venv .venv
  fi
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
  sudo cp deploy/systemd/lol-history.service /etc/systemd/system/lol-history.service
  sudo systemctl daemon-reload
  sudo systemctl enable --now lol-history
  sudo systemctl restart lol-history
  sudo systemctl status lol-history --no-pager
else
  echo "Unknown mode: $MODE (use 'docker' or 'systemd')"
  exit 1
fi

if [[ -f /etc/nginx/sites-enabled/lolhistory.anilsolmaz.com ]]; then
  echo "Reloading Nginx..."
  sudo nginx -t && sudo systemctl reload nginx
fi

echo "Deployment complete. Health check:"
curl -sf http://127.0.0.1:8085/api/health && echo ""
