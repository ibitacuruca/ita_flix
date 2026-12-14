#!/bin/bash
# Instala o MediaMTX (culto ao vivo) e atualiza o ItaFlix no ita-server. Rodar com sudo.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"

echo "== MediaMTX"
id mediamtx >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin mediamtx
mkdir -p /opt/mediamtx /etc/mediamtx
install -m 755 -o root -g root "$DIR/mediamtx" /opt/mediamtx/mediamtx
install -m 640 -o root -g mediamtx "$DIR/mediamtx.yml" /etc/mediamtx/mediamtx.yml
install -m 644 -o root -g root "$DIR/mediamtx.service" /etc/systemd/system/mediamtx.service

echo "== ItaFlix (versão com o culto ao vivo)"
rm -rf /opt/itaflix/app
cp -r "$DIR/app" /opt/itaflix/app
chown -R root:root /opt/itaflix/app

systemctl daemon-reload
systemctl enable --now mediamtx
systemctl restart mediamtx itaflix
sleep 4
systemctl is-active mediamtx itaflix
echo
echo "Pronto. OBS → rtmp://192.168.10.207/ao-vivo  (ou srt://192.168.10.207:8890?streamid=publish:ao-vivo)"
