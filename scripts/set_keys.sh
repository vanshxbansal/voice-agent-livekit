#!/usr/bin/env bash
# Asks for the three provider keys with hidden input and saves them in .env.
# Press Enter to keep a key as it is. Keys are never printed or passed as command arguments.
set -euo pipefail
cd "$(dirname "$0")/.."
env_file="${ENV_FILE:-.env}"
[ -f "$env_file" ] || { echo "$env_file not found. Run ./scripts/init_env.sh first."; exit 1; }
umask 077
tmp=""
trap '[ -z "$tmp" ] || rm -f "$tmp"' EXIT

for name in DEEPGRAM_API_KEY GROQ_API_KEY CARTESIA_API_KEY; do
  while true; do
    printf '%s (hidden, Enter to skip): ' "$name"
    IFS= read -rs value || value=""
    echo
    value="${value//[[:space:]]/}"
    case "$value" in
      *[!A-Za-z0-9_.-]*) echo "  That has unexpected characters. Paste only the key." ;;
      *) break ;;
    esac
  done
  if [ -z "$value" ]; then echo "  unchanged"; continue; fi

  tmp="$(mktemp "$env_file.XXXXXX")"
  found=""
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      "$name="*) printf '%s=%s\n' "$name" "$value"; found=1 ;;
      *) printf '%s\n' "$line" ;;
    esac
  done < "$env_file" > "$tmp"
  [ -n "$found" ] || printf '%s=%s\n' "$name" "$value" >> "$tmp"
  mv "$tmp" "$env_file"
  tmp=""
  echo "  saved"
done
