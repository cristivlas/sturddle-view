#!/bin/sh
# truncate an instance's log and AI transcript; -a: archive and index first
# usage: nukelogs.sh [-a] [TAG]   (TAG: the --instance tag, default main)
index=--no-index
if [ "$1" = "-a" ]; then
    index=
    shift
fi
here=$(dirname "$0")
py=$here/../.venv/bin/python
[ -x "$py" ] || py=python3
exec "$py" "$here/ai_index.py" $index --nuke "${1:-main}"
