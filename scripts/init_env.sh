#!/usr/bin/env bash
# Creates .env from .env.example and fills every __GENERATE__ with a random value.
# Never overwrites an existing .env and never prints a secret.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -e .env ]; then echo ".env already exists, leaving it alone"; exit 0; fi
umask 077
while IFS= read -r line || [ -n "$line" ]; do
  case "$line" in
    *=__GENERATE__) printf '%s=%s\n' "${line%%=*}" "$(openssl rand -hex 24)" ;;
    *) printf '%s\n' "$line" ;;
  esac
done < .env.example > .env
echo "Created .env. Add your DEEPGRAM, GROQ and CARTESIA keys."
echo "The operator page asks for OPERATOR_KEY, which is in .env."
