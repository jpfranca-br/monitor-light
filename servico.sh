#!/usr/bin/env bash
# Deixa o monitor rodando sempre, iniciando junto com o computador (systemd).
set -e
cd "$(dirname "$0")"
PASTA="$(pwd)"
[ -x .venv/bin/python ] && [ -f .env ] || { echo "Rode antes: bash instalar.sh"; exit 1; }
[ -d /run/systemd/system ] || { echo "Este sistema não usa systemd. Use: bash iniciar.sh"; exit 1; }
sudo tee /etc/systemd/system/monitor-light.service >/dev/null <<UNIT
[Unit]
Description=Monitor de quedas de luz
Wants=network-online.target time-sync.target
After=network-online.target time-sync.target

[Service]
User=$(id -un)
WorkingDirectory=$PASTA
ExecStart="$PASTA/.venv/bin/python" -u app.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
# espera o relógio acertar pela internet antes de medir horários (no WSL, quem acerta é o Windows)
grep -qi microsoft /proc/version || sudo systemctl enable systemd-time-wait-sync.service 2>/dev/null || true
sudo systemctl daemon-reload
sudo systemctl enable monitor-light.service
sudo systemctl restart monitor-light.service
sleep 4
systemctl --no-pager --lines=5 status monitor-light.service || true
echo; echo "Acompanhar: journalctl -u monitor-light -f"
echo "Parar:      sudo systemctl stop monitor-light"
