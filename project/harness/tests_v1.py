"""My tests of the script's memory engine (the copy with only FIX 1 and FIX 2, project/jk-memorygraph-fixed).
Each test starts from empty databases. Results go to ../../results/10_*.json.

  t_dual_write   Neo4j goes down between the PostgreSQL commit and the graph update (the script's own warning)
  t_case         "alex" vs "Alex": PostgreSQL compares lower(), Neo4j MERGE compares exact names
  t_concurrent   two processes update the same fact at the same moment
  t_users        a second person's memories in the same store
  t_relevance    similarity scores for true, negated, tentative and unrelated sentences
  t_persistence  restart / down / down -v of the containers
  t_timing       where the ~5 s per command goes
  bench          20 questions with known answers (bench_data.py)

usage: python tests_v1.py [test ...]   (default: all)"""
import multiprocessing as mp
import sys
import time

from common import load_app, reset, compose, wait_ready, cypher, sql, save, quiet, sh
import bench_data as B

APP = None


def engine():
    global APP
    if APP is None:
        APP = load_app("jk-memorygraph-fixed")
    e, _ = quiet(APP.MemoryEngine)
    return e


def graph_facts():
    rows = cypher("MATCH (s:Entity)-[r:FACT]->(o:Entity) RETURN s.name, r.predicate, o.name, r.isCurrent "
                  "ORDER BY r.createdAt")
    return [r.replace('"', "") for r in rows[1:]]


def pg_facts():
    return [" | ".join(r) for r in sql("SELECT subject, predicate, object, is_current FROM facts ORDER BY created_at")]


# ----------------------------------------------------------------------------------------------------------------
def t_dual_write():
    reset()
    e = engine()
    quiet(e.add_fact, "Alex", "prefers_backend_language", "Python")
    sh("docker", "stop", "jk-memory-neo4j")
    err = None
    try:
        quiet(e.add_fact, "Alex", "prefers_backend_language", "Go")
    except Exception as ex:  # noqa: BLE001
        err = f"{type(ex).__name__}: {str(ex).splitlines()[0][:160]}"
    e.close()
    sh("docker", "start", "jk-memory-neo4j")
    wait_ready()
    e2 = engine()
    q = "Which backend language does Alex prefer?"
    found, _ = quiet(e2.search_graph, q)
    e2.close()
    return {"error_when_neo4j_down": err, "postgres_after": pg_facts(), "neo4j_after": graph_facts(),
            "ask_graph_facts_after_restart": [f"{f['subject']} --{f['predicate']}--> {f['object']}" for f in found],
            "consistent": False if [f for f in found if f["object"] == "Python"] else True}


def t_case():
    reset()
    e = engine()
    quiet(e.add_fact, "Alex", "prefers_backend_language", "Go")
    quiet(e.add_fact, "alex", "prefers_backend_language", "Rust")
    found, _ = quiet(e.search_graph, "Which backend language does Alex prefer?")
    e.close()
    cur_graph = [f for f in found]
    return {"postgres": pg_facts(), "neo4j": graph_facts(),
            "graph_current_languages": sorted({f["object"] for f in cur_graph if "language" in f["predicate"]}),
            "neo4j_entity_nodes": [r.replace('"', "") for r in cypher("MATCH (e:Entity) RETURN e.name ORDER BY e.name")[1:]]}


def _racer(idx, barrier, q, trials):
    import os
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    app = load_app("jk-memorygraph-fixed")
    e, _ = quiet(app.MemoryEngine)
    for t in range(trials):
        pred = f"race_{t}" if t % 2 else "prefers_backend_language"   # odd trials: no existing fact
        barrier.wait()
        try:
            quiet(e.add_fact, "Alex", pred, f"Lang{t}_{idx}")
            q.put((t, idx, "ok", ""))
        except Exception as ex:  # noqa: BLE001
            q.put((t, idx, type(ex).__name__, str(ex).splitlines()[0][:140]))
        barrier.wait()
    e.close()


def t_concurrent(trials=20):
    reset()
    e = engine()
    quiet(e.add_fact, "Alex", "prefers_backend_language", "Python")
    e.close()
    ctx = mp.get_context("spawn")
    barrier, q = ctx.Barrier(2), ctx.Queue()
    ps = [ctx.Process(target=_racer, args=(i, barrier, q, trials)) for i in range(2)]
    for p in ps:
        p.start()
    out = [q.get() for _ in range(2 * trials)]
    for p in ps:
        p.join()
    by_trial = {}
    for t, i, status, msg in out:
        by_trial.setdefault(t, []).append((i, status, msg))
    errors = [(t, i, s, m) for t, i, s, m in out if s != "ok"]
    pg_cur = sql("SELECT predicate, count(*) FROM facts WHERE is_current GROUP BY predicate ORDER BY predicate")
    neo_cur = cypher("MATCH (:Entity {name:'Alex'})-[r:FACT]->() WHERE r.isCurrent RETURN r.predicate, count(*) "
                     "ORDER BY r.predicate")[1:]
    neo_multi = [r for r in neo_cur if int(r.split(",")[-1]) > 1]
    return {"trials": trials, "attempts": 2 * trials, "errors": len(errors),
            "error_kinds": sorted({f"{s}: {m}" for _, _, s, m in errors}),
            "trials_with_an_error": sorted({t for t, *_ in errors}),
            "postgres_current_per_predicate_max": max(int(c) for _, c in pg_cur),
            "neo4j_predicates_with_2plus_current": len(neo_multi), "neo4j_examples": neo_multi[:4]}


def t_users():
    reset()
    e = engine()
    quiet(e.teach, B.EPISODES[0][2], "alex-day-1")
    quiet(e.teach, "Bob said he prefers Java for backend services and is building a multiplayer game server.",
          "bob-day-1")
    quiet(e.add_fact, "Alex", "prefers_backend_language", "Python")
    quiet(e.add_fact, "Bob", "prefers_backend_language", "Java")
    q = "Which backend language do I prefer?"          # asked by Bob; the engine has no notion of "I"
    eps, _ = quiet(e.search_episodes, q)
    facts, _ = quiet(e.search_graph, q)
    e.close()
    return {"asked_by": "Bob", "question": q,
            "episodes": [(r[1], round(float(r[4]), 3), r[2][:70]) for r in eps],
            "graph_facts": [f"{f['subject']} --{f['predicate']}--> {f['object']}" for f in facts],
            "schema_has_user_column": bool(sql("SELECT 1 FROM information_schema.columns WHERE table_name='episodes' "
                                               "AND column_name IN ('user_id','tenant_id')"))}


def t_relevance():
    e = engine()
    q = "Which backend language does Alex prefer?"
    cands = ["Alex prefers Python for backend development.",
             "Alex does not prefer Python for backend development.",
             "Alex might switch to Go for backend development someday.",
             "Bob prefers Java for backend development.",
             "Alex used to prefer Python, but now uses Go.",
             "Alex's favourite food is pasta."]
    import numpy as np
    qv = np.array(e.embed(q))
    rows = [(c, round(float(np.dot(qv, np.array(e.embed(c)))), 3)) for c in cands]
    pair = round(float(np.dot(np.array(e.embed(cands[0])), np.array(e.embed(cands[1])))), 3)
    e.close()
    return {"question": q, "similarity": rows, "prefers_vs_does_not_prefer": pair}


def t_persistence():
    reset()
    e = engine()
    quiet(e.teach, B.EPISODES[0][2], "day-1")
    quiet(e.add_fact, "Alex", "prefers_backend_language", "Python")
    e.close()

    def counts():
        return {"episodes": int(sql("SELECT count(*) FROM episodes")[0][0]),
                "graph_facts": int(cypher("MATCH ()-[r:FACT]->() RETURN count(r)")[1])}
    out = {"before": counts()}
    compose("restart"); wait_ready(); out["after_restart"] = counts()
    compose("down"); compose("up", "-d"); wait_ready(); out["after_down_up"] = counts()
    compose("down", "-v"); compose("up", "-d"); wait_ready()
    try:
        out["after_down_-v_up"] = {"episodes": int(sql("SELECT count(*) FROM episodes")[0][0])}
    except RuntimeError as ex:
        out["after_down_-v_up"] = {"episodes": f"table gone: {str(ex).splitlines()[0][:80]}",
                                   "graph_facts": int(cypher("MATCH ()-[r:FACT]->() RETURN count(r)")[1])}
    return out


def t_timing(n=5):
    reset()
    import subprocess
    import os
    app = str((load_app.__globals__["PROJECT"] / "jk-memorygraph-fixed" / "app.py"))
    py = str(load_app.__globals__["PROJECT"] / "jk-memorygraph" / ".venv" / "bin" / "python")
    subprocess.run([py, app, "teach", "--session", "day-1", "--text", B.EPISODES[0][2]], capture_output=True)
    walls = []
    for _ in range(n):
        t0 = time.time()
        subprocess.run([py, app, "ask", "--question", "Which backend language does Alex prefer?"],
                       capture_output=True, env=dict(os.environ))
        walls.append(time.time() - t0)
    APPm = load_app("jk-memorygraph-fixed")
    t0 = time.time(); e, _ = quiet(APPm.MemoryEngine); t_init = time.time() - t0
    t0 = time.time(); e.embed("warm up"); t_warm = time.time() - t0
    ts = []
    for _ in range(n):
        t0 = time.time(); quiet(e.ask, "Which backend language does Alex prefer?"); ts.append(time.time() - t0)
    e.close()
    walls.sort(); ts.sort()
    return {"cli_ask_wall_s_median": round(walls[n // 2], 2), "engine_init_s": round(t_init, 2),
            "first_embed_s": round(t_warm, 3), "ask_in_process_ms_median": round(ts[n // 2] * 1000, 1)}


# ----------------------------------------------------------------------------------------------------------------
def bench(app_folder="jk-memorygraph-fixed"):
    """load the benchmark memories through the engine, then score 20 questions"""
    reset()
    app = load_app(app_folder)
    e, _ = quiet(app.MemoryEngine)
    idmap = {}
    for eid, sess, text in B.EPISODES:
        uid, _ = quiet(e.teach, text, sess)
        idmap[str(uid)] = eid
        for after, s, p, o in B.FACTS:
            if after == eid:
                quiet(e.add_fact, s, p, o)
    rows = []
    for qid, q, kind, gold, stale, fact in B.QUESTIONS:
        eps, _ = quiet(e.search_episodes, q)
        facts, _ = quiet(e.search_graph, q)
        ranked = [idmap[r[0]] for r in eps]
        got = [(f["subject"], f["predicate"], f["object"]) for f in facts]
        rows.append({"id": qid, "q": q, "kind": kind, "ranked": ranked,
                     "top_sim": round(float(eps[0][4]), 3) if eps else None,
                     "r1": ranked[:1] and ranked[0] in gold, "r5": any(x in gold for x in ranked[:5]),
                     "stale1": bool(ranked[:1] and ranked[0] in stale),
                     "fact_expected": fact, "facts_returned": len(got),
                     "fact_hit": (tuple(fact) in got) if fact else None})
    e.close()
    cur = [r for r in rows if r["kind"] == "current"]
    with_stale = [r for r in rows if r["kind"] == "current" and any(q[0] == r["id"] and q[4] for q in B.QUESTIONS)]
    fq = [r for r in rows if r["fact_expected"]]
    summary = {"questions": len(rows), "episodes": len(B.EPISODES), "facts": len(B.FACTS),
               "episode_recall_at_1": sum(r["r1"] for r in rows), "episode_recall_at_5": sum(r["r5"] for r in rows),
               "current_questions_with_an_outdated_episode": len(with_stale),
               "outdated_episode_ranked_first": sum(r["stale1"] for r in with_stale),
               "fact_questions": len(fq), "graph_hit": sum(bool(r["fact_hit"]) for r in fq),
               "graph_facts_returned_avg": round(sum(r["facts_returned"] for r in fq) / len(fq), 1),
               "graph_precision_avg": round(sum((1 / r["facts_returned"]) if r["fact_hit"] else 0 for r in fq)
                                            / len(fq), 3),
               "graph_returned_zero": sum(r["facts_returned"] == 0 for r in fq)}
    return {"summary": summary, "rows": rows}


TESTS = {"dual_write": t_dual_write, "case": t_case, "concurrent": t_concurrent, "users": t_users,
         "relevance": t_relevance, "persistence": t_persistence, "timing": t_timing, "bench": bench}

if __name__ == "__main__":
    names = sys.argv[1:] or list(TESTS)
    for n in names:
        t0 = time.time()
        r = TESTS[n]()
        r = {"test": n, "seconds": round(time.time() - t0, 1), **r}
        save(f"10_v1_{n}.json", r)
        print({k: v for k, v in r.items() if k not in ("rows",)} if n != "bench" else r["summary"])
