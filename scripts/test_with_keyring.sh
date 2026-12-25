#!/usr/bin/env bash
# Isolate the Linux Secret Service integration test from the runner's login session.
set -euo pipefail
export XDG_RUNTIME_DIR="$(mktemp -d)"
export XDG_DATA_HOME="$XDG_RUNTIME_DIR/data"
mkdir -p "$XDG_DATA_HOME"
python -c 'import secrets, sys; sys.stdout.write(secrets.token_hex())' |
  gnome-keyring-daemon --unlock --components=secrets
export PYTHON_KEYRING_BACKEND=keyring.backends.SecretService.Keyring
python -m pytest "$@"
