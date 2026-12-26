#!/bin/sh
# EXTERN="$(grep -e 'extern[^A-Za-z0-9_]' $(find . -name *.c))"   (until 2026-12-26: also scanned agent/rl/.venv)
EXTERN="$(grep -e 'extern[^A-Za-z0-9_]' $(find . -name '*.c' -not -path '*/.venv/*'))"
if [ -n "$EXTERN" ] ; then
	echo "extern found in .c files:\n${EXTERN}"
	exit 1
fi
