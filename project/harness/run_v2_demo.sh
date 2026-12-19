#!/bin/bash
# The same story as the script's demo, run with my V2 (project/jk-memorygraph-v2), one fresh process per command.
# Adds: provenance (--source / why), the outbox while Neo4j is stopped, a tentative fact, a second user, forget-user,
# and one answer from a local LLM (Ollama, qwen3:8b). Records output, exit code and wall time to OUT/transcript.txt.
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:?usage: run_v2_demo.sh OUT_DIR}"
mkdir -p "$OUT"; OUT="$(cd "$OUT" && pwd)"
cd "$HERE/jk-memorygraph-v2"
export PG_DSN="postgresql://memoryuser:memorypass@localhost:55432/memorydb"
export HF_HUB_OFFLINE=1
PY="$HERE/jk-memorygraph/.venv/bin/python"
LOG="$OUT/transcript.txt"; : > "$LOG"
run() {
  echo "\$ python app.py $*" | tee -a "$LOG"
  local t0=$(python3 -c 'import time;print(time.time())')
  "$PY" app.py "$@" 2>&1 | grep -v "Loading weights" > "$OUT/.out"; local rc=${PIPESTATUS[0]}
  local t1=$(python3 -c 'import time;print(time.time())')
  cat "$OUT/.out" | tee -a "$LOG"
  printf '[exit %s · %.1f s]\n\n' "$rc" "$(python3 -c "print($t1-$t0)")" | tee -a "$LOG"
}
note() { echo "### $*" | tee -a "$LOG"; }
eid() { sed -n 's/.*Episode saved: \([0-9a-f-]*\).*/\1/p' "$OUT/.out"; }
cypher() {
  echo "cypher> $1" | tee -a "$LOG"
  docker exec jk-memory-neo4j cypher-shell -u neo4j -p memorypass123 "$1" 2>&1 | tee -a "$LOG"; echo | tee -a "$LOG"
}
psqlq() {
  echo "psql> $1" | tee -a "$LOG"
  docker exec jk-memory-postgres psql -U memoryuser -d memorydb -c "$1" 2>&1 | tee -a "$LOG"; echo | tee -a "$LOG"
}

note "day 1"
run --user alex teach --session day-1 --text "In our first planning session, Alex said that Python is the preferred backend programming language. Alex is building a personal finance application."
D1=$(eid)
run --user alex fact --subject Alex --predicate prefers_backend_language --object Python --source "$D1"
run --user alex fact --subject Alex --predicate building_project --object "Personal Finance Application" --source "$D1"
note "day 2"
run --user alex teach --session day-2 --text "In the second planning session, Alex said the personal finance application is complete. Alex has started a new project called Travel Planner and now prefers Go for backend development."
D2=$(eid)
run --user alex fact --subject Alex --predicate prefers_backend_language --object Go --source "$D2"
run --user alex fact --subject alex --predicate "building project" --object "Travel Planner" --source "$D2"
run --user alex ask --question "What backend language does Alex prefer now?"
run --user alex ask --question "What did Alex previously prefer for backend development?"
run --user alex history --subject Alex --predicate prefers_backend_language
run --user alex why --subject Alex --predicate prefers_backend_language
note "Neo4j stops; a new fact arrives"
docker stop jk-memory-neo4j >/dev/null && echo "(docker stop jk-memory-neo4j)" | tee -a "$LOG"
run --user alex teach --session day-3 --text "Alex mentioned that the Travel Planner frontend uses React and that Alex deploys services on Fly.io."
D3=$(eid)
run --user alex fact --subject Alex --predicate deploys_on --object Fly.io --source "$D3"
psqlq "SELECT seq, kind, payload->>'object' AS object, attempts, last_error, applied_at FROM outbox ORDER BY seq;"
run --user alex ask --question "Where does Alex deploy services?"
docker start jk-memory-neo4j >/dev/null && echo "(docker start jk-memory-neo4j)" | tee -a "$LOG"
for i in $(seq 1 60); do docker exec jk-memory-neo4j cypher-shell -u neo4j -p memorypass123 "RETURN 1" >/dev/null 2>&1 && break; sleep 2; done
run --user alex sync
run --user alex ask --question "Where does Alex deploy services?"
note "a maybe is not a fact"
run --user alex teach --session day-4 --text "Alex said they might try Rust for the Travel Planner's route optimizer, but nothing is decided yet."
D4=$(eid)
run --user alex fact --subject Alex --predicate prefers_backend_language --object Rust --source "$D4" --tentative
run --user alex ask --question "Which backend language does Alex prefer?"
note "a second user"
run --user bob teach --session bob-day-1 --text "Bob prefers Java for backend services and is building a multiplayer game server."
run --user bob fact --subject Bob --predicate prefers_backend_language --object Java
run --user bob ask --question "Which backend language do I prefer?"
cypher "MATCH (s:Entity)-[r:FACT]->(o:Entity) RETURN s.user_id AS user, s.name, r.predicate, r.status, o.name ORDER BY user, r.validFrom;"
note "forget"
run --user bob forget-user
psqlq "SELECT user_id, count(*) FROM episodes GROUP BY user_id;"
note "answer with a local LLM"
run --user alex ask --question "What backend language does Alex prefer now?" --answer
rm -f "$OUT/.out"
# never publish local home paths: tracebacks print absolute file names
sed -i "" "s#$HERE/#<project>/#g" "$LOG"
