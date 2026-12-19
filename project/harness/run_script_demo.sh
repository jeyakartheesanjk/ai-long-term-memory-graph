#!/bin/bash
# Runs the script's demo commands (sections 29:00-39:00) exactly as written, one fresh process each,
# and records every command, its output, exit code and wall time. Only difference from the script:
# PG_DSN points at port 55432 because 5432 is used by another PostgreSQL on this machine.
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:?usage: run_script_demo.sh OUT_DIR [app_dir]}"
APP="${2:-jk-memorygraph}"
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"
cd "$HERE/$APP"
export PG_DSN="postgresql://memoryuser:memorypass@localhost:55432/memorydb"
export HF_HUB_OFFLINE=1          # the model is already in the local cache; no network calls during the demo
PY="$HERE/jk-memorygraph/.venv/bin/python"   # one venv for both copies
LOG="$OUT/transcript.txt"; : > "$LOG"
run() {
  echo "\$ python app.py $*" | tee -a "$LOG"
  local t0=$(python3 -c 'import time;print(time.time())')
  "$PY" app.py "$@" > "$OUT/.out" 2>&1; local rc=$?
  local t1=$(python3 -c 'import time;print(time.time())')
  cat "$OUT/.out" | tee -a "$LOG"
  printf '[exit %s · %.1f s]\n\n' "$rc" "$(python3 -c "print($t1-$t0)")" | tee -a "$LOG"
}
psqlq() {
  echo "psql> $1" | tee -a "$LOG"
  docker exec jk-memory-postgres psql -U memoryuser -d memorydb -c "$1" 2>&1 | tee -a "$LOG"; echo | tee -a "$LOG"
}
cypher() {
  echo "cypher> $1" | tee -a "$LOG"
  docker exec jk-memory-neo4j cypher-shell -u neo4j -p memorypass123 "$1" 2>&1 | tee -a "$LOG"; echo | tee -a "$LOG"
}
# 29:00 teach + facts
run teach --session day-1 --text "In our first planning session, Alex said that Python is the preferred backend programming language. Alex is building a personal finance application."
run fact --subject Alex --predicate prefers_backend_language --object Python
run fact --subject Alex --predicate building_project --object "Personal Finance Application"
cypher "MATCH (s:Entity)-[r:FACT]->(o:Entity) RETURN s.name, r.predicate, r.isCurrent, o.name;"
psqlq "SELECT session_id, content, created_at FROM episodes;"
psqlq "SELECT subject, predicate, object, is_current FROM facts ORDER BY created_at;"
# 32:00 new process, ask
run ask --question "Which backend language does Alex prefer?"
run ask --question "What project is Alex building?"
# 35:00 update
run teach --session day-2 --text "In the second planning session, Alex said the personal finance application is complete. Alex has started a new project called Travel Planner and now prefers Go for backend development."
run fact --subject Alex --predicate prefers_backend_language --object Go
run fact --subject Alex --predicate building_project --object "Travel Planner"
run history --subject Alex --predicate prefers_backend_language
run ask --question "What backend language does Alex prefer now?"
run ask --question "What did Alex previously prefer for backend development?"
# 39:00 the script's keyword-vs-embedding example
run ask --question "What programming language does Alex use on the server side?"
cypher "MATCH (s:Entity)-[r:FACT]->(o:Entity) RETURN s.name, r.predicate, r.isCurrent, o.name ORDER BY r.createdAt;"
psqlq "SELECT subject, predicate, object, is_current, supersedes IS NOT NULL AS has_supersedes FROM facts ORDER BY created_at;"
rm -f "$OUT/.out"
# never publish local home paths: tracebacks print absolute file names
sed -i "" "s#$HERE/#<project>/#g" "$LOG"
