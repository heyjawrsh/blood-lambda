#!/bin/sh
# Entry point for the Lambda runtime check. See README.md.
# An inherited CDPATH would make cd print the folder, or pick another one.
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 2
if ! command -v python3 >/dev/null 2>&1; then
  echo "cannot run: python3 is not on PATH" >&2
  exit 2
fi
PYTHONDONTWRITEBYTECODE=1
export PYTHONDONTWRITEBYTECODE
exec python3 "$here/check.py" "$@"
