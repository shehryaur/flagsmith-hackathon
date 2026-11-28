#!/bin/bash
# usage: wait_subq.sh dir name1 name2 ...  -> waits until each name has .answer.md or a failure in .log
cd "$1"; shift
while true; do
  pending=0
  for q in "$@"; do
    if [ ! -s "$q.answer.md" ] && ! grep -q -E "no content|HTTP|Traceback" "$q.log" 2>/dev/null; then pending=1; fi
  done
  [ $pending = 0 ] && break
  sleep 10
done
for q in "$@"; do echo "== $q: $(cat $q.log 2>/dev/null | tail -1)"; done
