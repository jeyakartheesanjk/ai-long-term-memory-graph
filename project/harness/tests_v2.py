"""The same tests against my V2 (project/jk-memorygraph-v2), plus a benchmark that runs BOTH versions on the
original 20 questions and on 10 holdout questions written after V2 was frozen. Results: ../../results/2*_*.json

usage: python tests_v2.py [test ...]   (default: all except answers)"""
import logging
import multiprocessing as mp
import re
import sys
import time

from common import load_app, reset, wait_ready, cypher, sql, save, quiet, sh, compose
import bench_data as B

USER = "team"
logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)   # "property source does not exist yet"


def v2(user=USER):
    return load_app("jk-memorygraph-v2").MemoryEngine(user, quiet=True)


def v1():
    e, _ = quiet(load_app("jk-memorygraph-fixed").MemoryEngine)
    return e


def graph_facts():
    rows = cypher("MATCH (s:Entity)-[r:FACT]->(o:Entity) RETURN s.name, r.predicate, o.name, r.status "
                  "ORDER BY r.validFrom")
    return [r.replace('"', "") for r in rows[1:]]


def pg_facts():
    return [" | ".join(r) for r in sql("SELECT subject, predicate, object, status FROM facts ORDER BY valid_from")]


def t_dual_write():
    reset()
    e = v2()
    e.add_fact("Alex", "prefers_backend_language", "Python")
    sh("docker", "stop", "jk-memory-neo4j")
    err = None
    try:
        e.add_fact("Alex", "prefers_backend_language", "Go")
    except Exception as ex:  # noqa: BLE001
        err = f"{type(ex).__name__}: {str(ex).splitlines()[0][:160]}"
    pending = sql("SELECT seq, kind, attempts, last_error FROM outbox WHERE applied_at IS NULL")
    while_down = e.recall("Which backend language does Alex prefer?")
    e.close()
    sh("docker", "start", "jk-memory-neo4j")
    wait_ready()
    e2 = v2()
    applied = e2.sync()
    after = graph_facts()
    # replay every event again: the graph must not change
    sql("UPDATE outbox SET applied_at = NULL")
    replayed = e2.sync()
    after_replay = graph_facts()
    r = e2.recall("Which backend language does Alex prefer?")
    e2.close()
    return {"error_when_neo4j_down": err, "outbox_pending_while_down": pending,
            "ask_while_down": {"graph_ok": while_down["graph_ok"],
                               "top_episode_count": len(while_down["episodes"])},
            "applied_after_restart": applied, "postgres_after": pg_facts(), "neo4j_after": after,
            "replayed_events": replayed, "neo4j_after_replay": after_replay,
            "replay_changed_graph": after != after_replay,
            "ask_graph_facts_after": [f"{f['subject']} --{f['predicate']}--> {f['object']} [{f['status']}]"
                                      for f in r["facts"]],
            "consistent": not any(f["object"] == "Python" for f in r["facts"])}


def t_case():
    reset()
    e = v2()
    e.add_fact("Alex", "prefers_backend_language", "Go")
    e.add_fact("alex", "Prefers backend language", "Rust")
    r = e.recall("Which backend language does Alex prefer?")
    e.close()
    return {"postgres": pg_facts(), "neo4j": graph_facts(),
            "graph_current_languages": sorted({f["object"] for f in r["facts"] if f["status"] == "current"}),
            "neo4j_entity_nodes": [x.replace('"', "") for x in cypher("MATCH (e:Entity) RETURN e.name ORDER BY "
                                                                         "e.name")[1:]]}


def _racer(idx, barrier, q, trials):
    import os
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    e = load_app("jk-memorygraph-v2").MemoryEngine(USER, quiet=True)
    for t in range(trials):
        pred = f"race_{t}" if t % 2 else "prefers_backend_language"
        barrier.wait()
        try:
            e.add_fact("Alex", pred, f"Lang{t}_{idx}")
            q.put((t, idx, "ok", ""))
        except Exception as ex:  # noqa: BLE001
            q.put((t, idx, type(ex).__name__, str(ex).splitlines()[0][:140]))
        barrier.wait()
    e.close()


def t_concurrent(trials=20):
    reset()
    e = v2()
    e.add_fact("Alex", "prefers_backend_language", "Python")
    e.close()
    ctx = mp.get_context("spawn")
    barrier, q = ctx.Barrier(2), ctx.Queue()
    ps = [ctx.Process(target=_racer, args=(i, barrier, q, trials)) for i in range(2)]
    for p in ps:
        p.start()
    out = [q.get() for _ in range(2 * trials)]
    for p in ps:
        p.join()
    errors = [(t, i, s, m) for t, i, s, m in out if s != "ok"]
    pg_cur = sql("SELECT predicate, count(*) FROM facts WHERE status='current' GROUP BY predicate")
    pg_rows = int(sql("SELECT count(*) FROM facts")[0][0])
    neo_cur = cypher("MATCH (:Entity)-[r:FACT]->() WHERE r.isCurrent RETURN r.predicate, count(*)")[1:]
    neo_multi = [r for r in neo_cur if int(r.split(",")[-1]) > 1]
    pending = int(sql("SELECT count(*) FROM outbox WHERE applied_at IS NULL")[0][0])
    return {"trials": trials, "attempts": 2 * trials, "errors": len(errors),
            "error_kinds": sorted({f"{s}: {m}" for _, _, s, m in errors}),
            "facts_stored": pg_rows, "facts_expected": 1 + 2 * trials,
            "postgres_current_per_predicate_max": max(int(c) for _, c in pg_cur),
            "neo4j_predicates_with_2plus_current": len(neo_multi), "outbox_pending": pending}


def t_users():
    reset()
    alex, bob = v2("alex"), v2("bob")
    alex.teach(B.EPISODES[0][2], "alex-day-1")
    bob.teach("Bob said he prefers Java for backend services and is building a multiplayer game server.", "bob-day-1")
    alex.add_fact("Alex", "prefers_backend_language", "Python")
    bob.add_fact("Bob", "prefers_backend_language", "Java")
    q = "Which backend language do I prefer?"
    r = bob.recall(q)
    with bob.pg() as conn:     # a buggy query that forgets "WHERE user_id = ..."
        buggy = [x[0] for x in conn.execute("SELECT session_id FROM episodes").fetchall()]
        tried = None
        try:
            conn.execute("INSERT INTO episodes (id, user_id, session_id, content, embedding) "
                         "SELECT gen_random_uuid(), 'alex', 'injected', 'x', embedding FROM episodes LIMIT 1")
        except Exception as ex:  # noqa: BLE001
            tried = f"{type(ex).__name__}: {str(ex).splitlines()[0][:120]}"
    admin = [x[0] for x in sql("SELECT session_id FROM episodes ORDER BY session_id")]
    alex.close(); bob.close()
    return {"asked_by": "bob", "question": q,
            "episodes": [(x["session"], round(x["similarity"], 3)) for x in r["episodes"]],
            "graph_facts": [f"{f['subject']} --{f['predicate']}--> {f['object']}" for f in r["facts"]],
            "buggy_query_without_where_as_bob": buggy, "same_query_as_db_superuser": admin,
            "bob_writing_a_row_for_alex": tried}


def t_contradiction():
    """'Alex said they might try Rust' recorded by an extractor that only knows 'prefers'"""
    out = {}
    for name in ("v1", "v2"):
        reset()
        e = v1() if name == "v1" else v2()
        add = (lambda *a, **k: quiet(e.add_fact, *a)) if name == "v1" else e.add_fact
        add("Alex", "prefers_backend_language", "Python")
        add("Alex", "prefers_backend_language", "Go")
        if name == "v1":
            add("Alex", "prefers_backend_language", "Rust")             # V1 has no other way to store it
            facts, _ = quiet(e.search_graph, "Which backend language does Alex prefer?")
            got = [f"{f['object']}" for f in facts if f["predicate"] == "prefers_backend_language"]
        else:
            e.add_fact("Alex", "prefers_backend_language", "Rust", tentative=True)
            r = e.recall("Which backend language does Alex prefer?")
            got = [f"{f['object']} [{f['status']}]" for f in r["facts"] if f["predicate"] == "prefers_backend_language"]
        out[name] = {"postgres": pg_facts() if name == "v2" else
                     [" | ".join(x) for x in sql("SELECT subject, predicate, object, is_current FROM facts "
                                                 "ORDER BY created_at")],
                     "answer_facts": got}
        e.close()
    return out


def t_forget():
    reset()
    alex, bob = v2("alex"), v2("bob")
    eid = alex.teach(B.EPISODES[0][2], "alex-day-1")
    alex.add_fact("Alex", "prefers_backend_language", "Python", source=eid)
    bob.teach("Bob prefers Java for backend services.", "bob-day-1")
    bob.add_fact("Bob", "prefers_backend_language", "Java")

    def counts():
        return {"pg_episodes": sql("SELECT user_id, count(*) FROM episodes GROUP BY user_id ORDER BY 1"),
                "pg_facts": sql("SELECT user_id, count(*) FROM facts GROUP BY user_id ORDER BY 1"),
                "outbox_rows_mentioning_Python": int(sql("SELECT count(*) FROM outbox WHERE payload::text "
                                                         "LIKE '%Python%'")[0][0]),
                "neo4j_nodes": cypher("MATCH (e:Entity) RETURN e.user_id, count(*) ORDER BY e.user_id")[1:]}
    before = counts()
    n = alex.forget_user()
    after = counts()
    alex.close(); bob.close()
    return {"before": before, "deleted": {"episodes": n[0], "facts": n[1]}, "after": after}


def t_timing(n=7):
    """median in-process times with the model already loaded (V1 and V2 measured on separate fresh databases)"""
    q = "Which backend language does Alex prefer?"
    res = {}
    for version in ("v1", "v2"):
        reset()
        e = v1() if version == "v1" else v2()
        call = (lambda f, *a: quiet(f, *a)) if version == "v1" else (lambda f, *a: f(*a))
        call(e.teach, B.EPISODES[0][2], "day-1")
        call(e.add_fact, "Alex", "prefers_backend_language", "Python")
        read = (lambda: quiet(e.ask, q)) if version == "v1" else (lambda: e.recall(q))
        for name, fn in (("ask", read), ("add_fact", lambda: call(e.add_fact, "Alex", "x_pred", "A" + str(time.time())))):
            fn()
            ts = []
            for _ in range(n):
                t0 = time.time(); fn(); ts.append(time.time() - t0)
            ts.sort()
            res[f"{version}_{name}_ms"] = round(ts[n // 2] * 1000, 1)
        e.close()
    return res


# ---------------------------------------------------------------------------------------------- benchmark
def _load(version):
    reset()
    e = v1() if version == "v1" else v2()
    idmap, back = {}, {}
    for eid, sess, text in B.EPISODES:
        uid = quiet(e.teach, text, sess)[0] if version == "v1" else e.teach(text, sess)
        idmap[str(uid)] = eid
        back[eid] = uid
        for after, s, p, o in B.FACTS:
            if after == eid:
                if version == "v1":
                    quiet(e.add_fact, s, p, o)
                else:
                    e.add_fact(s, p, o, source=back[eid])     # V2 records which episode a fact came from
    return e, idmap


def _retrieve(version, e, q, idmap):
    if version == "v1":
        eps, _ = quiet(e.search_episodes, q)
        facts, _ = quiet(e.search_graph, q)
        return [idmap[r[0]] for r in eps], [(f["subject"], f["predicate"], f["object"]) for f in facts], \
            round(float(eps[0][4]), 3)
    r = e.recall(q)
    return [idmap[x["id"]] for x in r["episodes"]], [(f["subject"], f["predicate"], f["object"]) for f in r["facts"]], \
        round(r["episodes"][0]["similarity"], 3)


def score(rows, questions):
    fq = [r for r in rows if r["fact_expected"]]
    with_stale = [r for r in rows if any(q[0] == r["id"] and q[4] for q in questions)]
    return {"questions": len(rows), "episode_recall_at_1": sum(r["r1"] for r in rows),
            "episode_recall_at_5": sum(r["r5"] for r in rows),
            "current_questions_with_an_outdated_episode": len(with_stale),
            "outdated_episode_ranked_first": sum(r["stale1"] for r in with_stale),
            "fact_questions": len(fq), "graph_hit": sum(bool(r["fact_hit"]) for r in fq),
            "graph_facts_returned_avg": round(sum(r["facts_returned"] for r in fq) / len(fq), 1),
            "graph_precision_avg": round(sum((1 / r["facts_returned"]) if r["fact_hit"] else 0 for r in fq)
                                         / len(fq), 3),
            "graph_returned_zero": sum(r["facts_returned"] == 0 for r in fq)}


def bench():
    out = {}
    for version in ("v1", "v2"):
        e, idmap = _load(version)
        for set_name, qs in (("main", B.QUESTIONS), ("holdout", B.HOLDOUT)):
            rows = []
            for qid, q, kind, gold, stale, fact in qs:
                ranked, got, top = _retrieve(version, e, q, idmap)
                want = fact if isinstance(fact, list) else ([fact] if fact else [])
                rows.append({"id": qid, "q": q, "kind": kind, "ranked": ranked, "top_sim": top,
                             "r1": bool(ranked) and ranked[0] in gold, "r5": any(x in gold for x in ranked[:5]),
                             "stale1": bool(ranked) and ranked[0] in stale, "fact_expected": want,
                             "facts_returned": len(got), "facts": got,
                             "fact_hit": any(tuple(w) in got for w in want) if want else None})
            out[f"{version}_{set_name}"] = {"summary": score(rows, qs), "rows": rows}
        e.close()
    return out


# ---------------------------------------------------------------------------------------------- LLM answers
def t_answers(model="qwen3:8b"):
    """Same local LLM, same prompt, same question: only the retrieved memory differs (V1 output vs V2 output)."""
    llm = load_app("jk-memorygraph-v2").llm_answer
    out = {"model": model, "rows": []}
    for version in ("v1", "v2"):
        e, _ = _load(version)
        for qid, q, *_ in B.QUESTIONS + B.HOLDOUT:
            if version == "v1":
                _, ctx = quiet(e.ask, q)
                ctx = ctx.split("[END MEMORY CONTEXT]")[0].replace("========== RETRIEVED MEMORY ==========", "").strip()
            else:
                ctx = e.context(q)[0]
            t0 = time.time()
            ans = llm(q, ctx, model)
            good, bad = B.ANSWERS[qid]
            ok = bool(re.search(good, ans, re.I))
            stale = (not ok) and bool(bad and re.search(bad, ans, re.I))
            out["rows"].append({"version": version, "id": qid, "q": q, "answer": ans, "correct": ok,
                                "stale_answer": stale, "seconds": round(time.time() - t0, 1)})
            print(version, qid, "OK " if ok else ("STALE" if stale else "MISS"), ans[:90], flush=True)
        e.close()
    for version in ("v1", "v2"):
        for set_name, pre in (("main", "q"), ("holdout", "h")):
            rs = [r for r in out["rows"] if r["version"] == version and r["id"].startswith(pre)]
            out[f"{version}_{set_name}"] = {"correct": sum(r["correct"] for r in rs), "of": len(rs),
                                            "stale_answers": sum(r["stale_answer"] for r in rs)}
    return out


NEUTRAL = ("Answer the question using only the memory below. If the memory does not contain the answer, say you do "
           "not know. Answer in one short sentence.\n\nMEMORY:\n{context}\n\nQUESTION: {question}")


def _ollama(prompt, model):
    import json as _j
    import urllib.request
    body = _j.dumps({"model": model, "prompt": prompt, "stream": False, "think": False,
                     "options": {"temperature": 0, "seed": 7}}).encode()
    req = urllib.request.Request("http://127.0.0.1:11434/api/generate", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        return _j.loads(resp.read())["response"].strip()


def t_answers_neutral(models=("qwen3:8b", "qwen3:1.7b")):
    """No hint about which memory to trust: the prompt only says 'use the memory below'."""
    ctxs = {}
    for version in ("v1", "v2"):
        e, _ = _load(version)
        for qid, q, *_ in B.QUESTIONS + B.HOLDOUT:
            if version == "v1":
                _, c = quiet(e.ask, q)
                c = c.split("[END MEMORY CONTEXT]")[0].replace("========== RETRIEVED MEMORY ==========", "").strip()
            else:
                c = e.context(q)[0]
            ctxs[(version, qid)] = (q, c)
        e.close()
    out = {"prompt": NEUTRAL, "rows": []}
    for model in models:
        for (version, qid), (q, c) in ctxs.items():
            ans = _ollama(NEUTRAL.format(context=c, question=q), model)
            good, bad = B.ANSWERS[qid]
            ok = bool(re.search(good, ans, re.I))
            stale = (not ok) and bool(bad and re.search(bad, ans, re.I))
            out["rows"].append({"model": model, "version": version, "id": qid, "answer": ans, "correct": ok,
                                "stale_answer": stale})
            print(model, version, qid, "OK " if ok else ("STALE" if stale else "MISS"), ans[:80], flush=True)
        for version in ("v1", "v2"):
            rs = [r for r in out["rows"] if r["model"] == model and r["version"] == version]
            out[f"{model}|{version}"] = {"correct": sum(r["correct"] for r in rs), "of": len(rs),
                                         "stale_answers": sum(r["stale_answer"] for r in rs),
                                         "misses": [r["id"] for r in rs if not r["correct"]]}
    return out


TESTS = {"dual_write": t_dual_write, "case": t_case, "concurrent": t_concurrent, "users": t_users,
         "contradiction": t_contradiction, "forget": t_forget, "timing": t_timing, "bench": bench,
         "answers": t_answers, "answers_neutral": t_answers_neutral}

if __name__ == "__main__":
    names = sys.argv[1:] or [n for n in TESTS if not n.startswith("answers")]
    for n in names:
        t0 = time.time()
        r = TESTS[n]()
        r = {"test": n, "seconds": round(time.time() - t0, 1), **r}
        save(f"20_v2_{n}.json", r)
        if n == "bench":
            for k, v in r.items():
                if isinstance(v, dict):
                    print(k, v["summary"])
        elif n.startswith("answers"):
            print({k: v for k, v in r.items() if k != "rows"})
        else:
            print(r)
