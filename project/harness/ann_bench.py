"""The script says: add HNSW or IVFFlat "after measuring recall and latency". This measures them.

Synthetic memory sentences (templates, no real data) are embedded with the same all-MiniLM-L6-v2 model and stored
in a separate database (annbench) inside the same PostgreSQL container. For 10k and 100k rows:
exact scan vs HNSW vs IVFFlat: build time, query latency (median / p95 over 200 queries), recall@10 vs exact.

usage: python ann_bench.py            -> ../../results/30_ann.json"""
import random
import statistics
import time
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

from common import save, sql, PROJECT
import os

PG_DSN = os.environ["PG_DSN"]

N_SIZES = (10_000, 100_000)
N_QUERIES = 200
CACHE = PROJECT.parent / "build" / "ann_cache.npz"     # embeddings, so a rerun does not re-embed (not published)

NAMES = ["Alex", "Priya", "Bob", "Mei", "Sam", "Lena", "Omar", "Kofi", "Ana", "Ravi", "Yuki", "Tom", "Ines", "Leo",
         "Zara", "Ivan", "Noor", "Hugo", "Maya", "Finn"]
VERBS = ["prefers", "switched to", "is learning", "complained about", "wants to try", "stopped using", "recommended",
         "is building a tool with", "asked a question about", "wrote notes on", "presented a demo of", "debugged"]
THINGS = ["Python", "Go", "Rust", "Java", "TypeScript", "PostgreSQL", "ClickHouse", "Neo4j", "Kubernetes", "React",
          "Vue", "Neovim", "VS Code", "Docker", "Kafka", "Redis", "Terraform", "Swift", "Kotlin", "Elixir", "SQLite",
          "GraphQL", "gRPC", "Flutter", "Pandas", "PyTorch", "Spark", "Airflow", "Linux", "WebAssembly"]
CONTEXT = ["for the billing service", "during the Monday standup", "for a side project", "for the mobile app",
           "after a production incident", "in the design review", "for data pipelines", "for the new dashboard",
           "while pairing with a teammate", "for the travel planner", "for the analytics team", "in a code review",
           "for the hackathon", "for the internal API", "before the release", "for machine learning experiments"]
TAIL = ["", " because it was faster", " but found the docs confusing", " and shared a link", " and wants feedback",
        " because the team asked", " after reading a blog post", " and is not sure yet"]


def sentences(n, seed):
    rnd = random.Random(seed)
    out = set()
    while len(out) < n:
        out.add(f"{rnd.choice(NAMES)} {rnd.choice(VERBS)} {rnd.choice(THINGS)} {rnd.choice(CONTEXT)}"
                f"{rnd.choice(TAIL)}{'' if rnd.random() < .7 else ' on day ' + str(rnd.randint(1, 400))}.")
    return sorted(out)


def embeddings():
    if CACHE.exists():
        z = np.load(CACHE)
        return z["docs"], z["queries"], float(z["embed_s"])
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")
    docs, queries = sentences(max(N_SIZES), 1), sentences(N_QUERIES, 2)
    t0 = time.time()
    D = model.encode(docs, batch_size=256, normalize_embeddings=True, convert_to_numpy=True).astype(np.float32)
    embed_s = time.time() - t0
    Q = model.encode(queries, normalize_embeddings=True, convert_to_numpy=True).astype(np.float32)
    CACHE.parent.mkdir(exist_ok=True)
    np.savez(CACHE, docs=D, queries=Q, embed_s=embed_s)
    return D, Q, embed_s


def timed_queries(conn, Q, k=10):
    ids, ts = [], []
    for q in Q:
        t0 = time.perf_counter()
        rows = conn.execute("SELECT id FROM docs ORDER BY embedding <=> %s LIMIT %s", (q, k)).fetchall()
        ts.append((time.perf_counter() - t0) * 1000)
        ids.append([r[0] for r in rows])
    ts.sort()
    return ids, round(statistics.median(ts), 2), round(ts[int(len(ts) * .95)], 2)


def recall(got, truth):
    return round(sum(len(set(g) & set(t)) for g, t in zip(got, truth)) / sum(len(t) for t in truth), 4)


def main():
    D, Q, embed_s = embeddings()
    sql("DROP DATABASE IF EXISTS annbench")
    sql("CREATE DATABASE annbench")
    dsn = PG_DSN.rsplit("/", 1)[0] + "/annbench"
    out = {"model": "all-MiniLM-L6-v2", "dim": int(D.shape[1]), "queries": N_QUERIES, "k": 10,
           "embed_seconds_for_100k": round(embed_s, 1), "sizes": {}}
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        register_vector(conn)
        for n in N_SIZES:
            conn.execute("DROP TABLE IF EXISTS docs")
            conn.execute("CREATE TABLE docs (id INT PRIMARY KEY, embedding vector(384) NOT NULL)")
            t0 = time.time()
            with conn.cursor().copy("COPY docs (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as cp:
                cp.set_types(["int4", "vector"])
                for i in range(n):
                    cp.write_row((i, D[i]))
            load_s = time.time() - t0
            conn.execute("VACUUM ANALYZE docs")
            r = {"load_s": round(load_s, 1),
                 "table_mb": round(conn.execute("SELECT pg_total_relation_size('docs')").fetchone()[0] / 2**20, 1)}
            truth, med, p95 = timed_queries(conn, Q)
            # numpy check that the database's exact scan is really exact
            npy = [list(np.argsort(-(D[:n] @ q))[:10]) for q in Q[:20]]
            r["exact"] = {"median_ms": med, "p95_ms": p95, "agrees_with_numpy": recall(truth[:20], npy)}

            t0 = time.time()
            conn.execute("SET maintenance_work_mem = '512MB'")
            # Docker gives the container a 64 MB /dev/shm; parallel index builds need more, so build single-threaded
            conn.execute("SET max_parallel_maintenance_workers = 0")
            conn.execute("CREATE INDEX docs_hnsw ON docs USING hnsw (embedding vector_cosine_ops)")
            r["hnsw_build_s"] = round(time.time() - t0, 1)
            r["hnsw_index_mb"] = round(conn.execute("SELECT pg_relation_size('docs_hnsw')").fetchone()[0] / 2**20, 1)
            for ef in (40, 100, 200):
                conn.execute(f"SET hnsw.ef_search = {ef}")
                got, med, p95 = timed_queries(conn, Q)
                r[f"hnsw_ef{ef}"] = {"median_ms": med, "p95_ms": p95, "recall_at_10": recall(got, truth)}
            conn.execute("DROP INDEX docs_hnsw")

            lists = max(10, n // 1000)
            t0 = time.time()
            conn.execute(f"CREATE INDEX docs_ivf ON docs USING ivfflat (embedding vector_cosine_ops) "
                         f"WITH (lists = {lists})")
            r["ivfflat_lists"] = lists
            r["ivfflat_build_s"] = round(time.time() - t0, 1)
            for probes in (1, 10):
                conn.execute(f"SET ivfflat.probes = {probes}")
                got, med, p95 = timed_queries(conn, Q)
                r[f"ivfflat_probes{probes}"] = {"median_ms": med, "p95_ms": p95, "recall_at_10": recall(got, truth)}
            conn.execute("DROP INDEX docs_ivf")
            out["sizes"][str(n)] = r
            print(n, r, flush=True)
    sql("DROP DATABASE annbench")
    save("30_ann.json", out)


if __name__ == "__main__":
    main()
