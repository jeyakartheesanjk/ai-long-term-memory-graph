#!/bin/bash
# Fresh, empty databases: remove this project's two containers AND their volumes, then start again.
# Touches only the compose project "jk-memorygraph" (containers jk-memory-postgres / jk-memory-neo4j).
set -e
cd "$(dirname "$0")/.."
docker compose -p jk-memorygraph -f compose.localhost.yml down -v >/dev/null 2>&1
docker compose -p jk-memorygraph -f compose.localhost.yml up -d >/dev/null 2>&1
for i in $(seq 1 60); do
  s=$(docker inspect -f '{{.State.Health.Status}}' jk-memory-postgres 2>/dev/null)
  docker exec jk-memory-neo4j cypher-shell -u neo4j -p memorypass123 "RETURN 1" >/dev/null 2>&1 && [ "$s" = healthy ] && { echo "databases ready (${i})"; exit 0; }
  sleep 2
done
echo "timeout waiting for databases"; exit 1
