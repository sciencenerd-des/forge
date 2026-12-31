#!/bin/sh
if [ "$3" = -c ]; then
  [ -z "${FORGE_CONTROL_TOKEN:-}" ] || exit 88
  printf 'probe\n' >> pair-probes
  exit 0
fi
[ -n "${FORGE_CONTROL_TOKEN:-}" ] || exit 89
touch launched
read -r unused
