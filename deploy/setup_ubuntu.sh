#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-$(cd "$(dirname "$0")/.." && pwd)}"
RUN_USER="${RUN_USER:-$(whoami)}"
ENABLE_LOCAL_ARENA="${ENABLE_LOCAL_ARENA:-0}"

echo "==> Setting up privyn-trad in $APP_DIR for user $RUN_USER"

# 1. Add 1G swap if missing (important for 1GB RAM VMs like GCP e2-micro)
if ! swapon --show | grep -q '/swapfile'; then
  echo "==> Creating 1G swapfile..."
  sudo fallocate -l 1G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# 2. Install Python venv & build tools
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip

# 3. Create venv & install lean production requirements
cd "$APP_DIR"
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements-prod.txt

# 4. Ensure log directories exist
mkdir -p logs/privyn_live_i05 logs/telegram_hourly_daemon logs/local_arena100

# 5. Check .env exists
if [ ! -f "$APP_DIR/.env" ]; then
  echo "WARNING: $APP_DIR/.env not found! Copy your .env before starting services."
fi

# 6. Install systemd unit files
install_service() {
  local name="$1"
  sed -e "s|__USER__|${RUN_USER}|g" -e "s|__APP_DIR__|${APP_DIR}|g" \
    "$APP_DIR/deploy/systemd/${name}.service" \
    | sudo tee "/etc/systemd/system/${name}.service" >/dev/null
}

install_service privyn-live
install_service privyn-telegram
install_service privyn-local-arena

sudo systemctl daemon-reload
sudo systemctl enable privyn-live privyn-telegram
if [ "$ENABLE_LOCAL_ARENA" = "1" ]; then
  sudo systemctl enable privyn-local-arena
fi

echo "==> Setup complete! Start bots with:"
echo "    sudo systemctl start privyn-live privyn-telegram"
echo "    (Important: stop the local Mac bot BEFORE starting privyn-live on cloud so they don't run at the same time!)"
