# JK MemoryGraph: long-term memory for AI agents with PostgreSQL + pgvector and Neo4j (educational POC)

Code and results for the Code with JK video *I Built an AI With Long-Term Memory That Actually Remembers Its
Experiences*.

> **Educational proof of concept, localhost only.** It stores and retrieves memories; it is not human-like memory and
> not a complete agent. The databases use the script's demo passwords: never expose them to a network.
> Embeddings measure topic, not truth.

| path | what |
|---|---|
| `jk-memorygraph/` | the script's code, verbatim (`app.py`, 327 lines; `docker-compose.yml`; `requirements.txt`) |
| `jk-memorygraph-fixed/` | the same file with my two one-line fixes, marked `# FIX 1` and `# FIX 2` |
| `jk-memorygraph-v2/` | my V2 (435 lines): each change and the test that found it is in its docstring |
| `compose.localhost.yml` | the script's compose file, with ports bound to 127.0.0.1 and PostgreSQL on 55432 |
| `harness/run_script_demo.sh` | runs the script's demo commands one fresh process at a time and records everything |
| `harness/run_v2_demo.sh` | the same story on V2, plus Neo4j down, a tentative fact, a second user, forget-user |
| `harness/tests_v1.py`, `tests_v2.py` | the failure tests and the benchmark (each test starts from empty databases) |
| `harness/bench_data.py` | the benchmark: 13 synthetic episodes, 18 facts, 20 questions + 10 holdout questions |
| `harness/ann_bench.py` | exact scan vs HNSW vs IVFFlat at 10k and 100k synthetic rows (separate database) |

## Run it

```sh
docker compose -p jk-memorygraph -f compose.localhost.yml up -d
cd jk-memorygraph-fixed            # or jk-memorygraph for the script's code as written
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export PG_DSN=postgresql://memoryuser:memorypass@localhost:55432/memorydb
.venv/bin/python app.py teach --session day-1 --text "Alex said Python is the preferred backend language."
.venv/bin/python app.py fact --subject Alex --predicate prefers_backend_language --object Python
.venv/bin/python app.py ask --question "Which backend language does Alex prefer?"
.venv/bin/python app.py history --subject Alex --predicate prefers_backend_language
```

V2 (`jk-memorygraph-v2/app.py`) takes `--user NAME` before the command and adds `sync`, `why`, `forget-user` and
`ask --answer` (an answer from a local Ollama model, optional). `harness/reset_dbs.sh` deletes this project's two
containers **and their volumes**, then starts them empty.

## What the tests found (Python 3.13.9, pgvector/pgvector:pg16 (16.16), neo4j:5 (5.26.35), macOS 27.3, Apple M1 Pro, December 17, 2026)

The script's code as written (`results/01_script_as_written`): 9 of 12 demo commands failed.
- Every `fact`: Neo4j 5 rejects `MERGE … MATCH` without `WITH` (**FIX 1**: add `WITH s`). PostgreSQL had already
  committed the fact, so the two stores disagreed from the first command.
- Every `ask`: `embed()` returns a Python list, psycopg sends `double precision[]`, and `<=>` has no operator for it
  (**FIX 2**: return the NumPy array; pgvector's adapter sends a real vector).

With the two fixes (`results/02_fixed_demo`, `results/10_*.json`):
- It remembers across processes and container restarts. "What does Alex prefer now?": the graph says Go, but the
  day-1 Python episode ranks first (0.646 vs 0.403).
- Neo4j stopped mid-update: PostgreSQL says Go, Neo4j still says Python, and nothing repairs it.
- `Alex` then `alex`: one current fact in PostgreSQL, two Alex nodes and two current languages in Neo4j.
- Two concurrent updates of one fact: 20 of 40 writes failed with a unique violation (one per trial).
- No user column: Bob's question returns Alex's episode first and both users' facts.
- Similarity to "Which backend language does Alex prefer?": "Alex prefers Python" 0.725, "Alex does not prefer
  Python" 0.664.
- About 4.8 s per command (loading PyTorch and the model); 33 ms per ask in a running process.

V2 (`results/03_v2_demo`, `results/20_*.json`; frozen as sha256 `7e46fe88054d9694…` before the holdout was written):
outbox (no lost update with Neo4j down, replay is idempotent), advisory lock (0 errors in 40 writes),
normalised names, `user_id` with PostgreSQL row-level security for the app role (Neo4j Community: a filter in every
query, application level), provenance, graph-guided recall, tentative facts, forget-user. add_fact
34 → 72 ms, recall 37 → 46 ms.

Benchmark, script's code (2 fixes) → V2 (`results/20_v2_bench.json`):

| set | right episode first | in top 5 | outdated episode first | graph returns the fact | graph precision |
|---|---|---|---|---|---|
| main, 20 questions | 13/20 → 17/20 | 20 → 20 | 4/5 → 0/5 | 16/18 → 16/18 | 0.19 → 0.81 |
| holdout, 10 questions written after the freeze | 8/10 → 7/10 | 9 → 9 | 1/2 → 0/2 | 7/9 → 7/9 | 0.21 → 0.65 |

On the holdout, V2 found the right episode first less often: when the graph picks the wrong fact, V2 puts that fact's
source episode first. A hard graph-first rule is brittle.

Answers from a local LLM given each version's memory, 30 questions (`results/20_v2_answers*.json`):

| model | prompt | script's memory | V2 memory |
|---|---|---|---|
| qwen3:8b | neutral | 30/30 | 30/30 |
| qwen3:1.7b | neutral | 28/30 | 29/30 |
| qwen3:8b | prefer current facts | 29/30 | 30/30 |

pgvector, 200 queries, top 10: median ms / recall@10 (`results/30_ann.json`):

| rows | exact | HNSW ef 40 | HNSW ef 100 | IVFFlat 1 probe | IVFFlat 10 probes |
|---|---|---|---|---|---|
| 10,000 | 4.2 | 0.9 / 99.7% | 1.1 / 99.9% | 0.9 / 66.0% | 4.3 / 100.0% |
| 100,000 | 21.2 | 1.9 / 97.7% | 2.8 / 99.4% | 1.3 / 66.2% | 4.1 / 98.9% |

## Limits that remain (V2)
Facts are entered by hand (no extraction) · no authentication or encryption · demo passwords · one machine (the
outbox sync is not a distributed worker) · no retention or consent rules · Neo4j isolation is application level ·
the benchmark is small and synthetic.
