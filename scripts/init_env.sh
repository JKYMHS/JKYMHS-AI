#!/usr/bin/env bash
# 서버용 `.env`를 만든다. 물어보는 값만 입력하면 되고, AI_API_KEY는 자동으로 만든다.
# 나머지 설정은 기본값(app/config.py)을 쓴다. 바꾸려면 `.env.example`의 줄을 `.env`에 더한다.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -e .env ]; then
  echo ".env가 이미 있습니다. 값을 바꾸려면 'nano .env'로 고치세요." >&2
  exit 1
fi

default_addr=$(hostname -I 2>/dev/null | awk '{print $1}')
read -rp "이 서버의 내부 IP [${default_addr:-127.0.0.1}]: " bind_addr
read -rp "DB 서버 IP: " db_host
read -rp "DB 계정 [ai_server]: " db_user
read -rsp "DB 비밀번호 (화면에 안 보임): " db_password
echo
read -rsp "Anthropic API 키 (없으면 Enter): " anthropic_key
echo

if [ -z "$db_host" ] || [ -z "$db_password" ]; then
  echo "DB 서버 IP와 비밀번호는 꼭 입력해야 합니다." >&2
  exit 1
fi
if [[ "$db_password" == *"'"* ]]; then
  echo "DB 비밀번호에 작은따옴표(')는 쓸 수 없습니다." >&2
  exit 1
fi

umask 077
cat > .env <<ENV
AI_BIND_ADDR=${bind_addr:-${default_addr:-127.0.0.1}}
AI_API_KEY=$(openssl rand -hex 32)
ANTHROPIC_API_KEY=$anthropic_key
AI_DB_HOST=$db_host
AI_DB_USER=${db_user:-ai_server}
AI_DB_PASSWORD='$db_password'
ENV
echo ".env를 만들었습니다."
