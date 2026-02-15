#!/bin/zsh
set -e
cd "$(dirname "$0")"
if python3 mail_mac_app.py; then
  exit 0
fi

echo "Tk arayuzu acilamadi, Web arayuz baslatiliyor..."
python3 mail_web_app.py
