"""JK MemoryGraph V2: my rebuild of the script's memory engine after testing it.

Same stack as the script (PostgreSQL + pgvector, Neo4j, all-MiniLM-L6-v2). What changed, and which test found it:

  1. Outbox. A fact and its graph event commit in ONE PostgreSQL transaction. `sync` replays events into Neo4j
     in order and idempotently (MERGE by fact id). Neo4j being down no longer loses the update.   (t_dual_write)
  2. Advisory lock per (user, subject, predicate). Two concurrent updates of the same fact now queue up instead
     of one of them crashing with a unique-index violation.                                        (t_concurrent)
  3. Normalised keys. "alex" and "Alex" are one entity in both stores.                                   (t_case)
  4. Users. Every row, node and relationship carries user_id. PostgreSQL enforces it with row-level security
     for the app role, so a query that forgets the WHERE clause still only sees one user.                 (t_users)
     Neo4j Community has no per-user security, so there it is a filter in every query (application level).
  5. Provenance. A fact can point at the episode it came from: `why` shows where a belief came from.
  6. Retrieval uses the graph: find the entities named in the question, walk 1-2 hops, rank those facts by
     embedding similarity, then put the episode the best fact came from first and push episodes whose fact
     was replaced to the back (or to the front for "before / previously" questions).                     (bench)
  7. Tentative statements ("might switch to Rust") are stored as tentative and never replace a current fact.
  8. forget-user deletes episodes, facts, graph and the outbox copies.

Still an educational POC: no fact extraction, no auth, demo passwords, one machine."""
import argparse
import json
import os
import re
import uuid

import numpy as np
import psycopg
from pgvector.psycopg import register_vector
from neo4j import GraphDatabase
from neo4j.exceptions import ServiceUnavailable, SessionExpired
from sentence_transformers import SentenceTransformer

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
EMBEDDING_DIM = 384

ADMIN_DSN = os.getenv("PG_ADMIN_DSN", os.getenv("PG_DSN", "postgresql://memoryuser:memorypass@localhost:5432/memorydb"))
APP_PASSWORD = os.getenv("PG_APP_PASSWORD", "memoryapppass")          # demo only, local container
APP_DSN = os.getenv("PG_APP_DSN", re.sub(r"//[^@]+@", f"//memory_app:{APP_PASSWORD}@", ADMIN_DSN))
NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "memorypass123")

HISTORY_WORDS = re.compile(r"\b(previous(ly)?|before|used to|earlier|originally|former(ly)?|in the past|old)\b", re.I)
GRAPH_DOWN = (ServiceUnavailable, SessionExpired, OSError)


def key(text):
    return re.sub(r"\s+", " ", text.strip().lower())


def pred_key(text):
    return re.sub(r"[\s-]+", "_", text.strip().lower())


class MemoryEngine:
    def __init__(self, user_id, quiet=False):
        if not user_id or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", user_id):
            raise ValueError("user_id: 1-64 letters, digits, . _ -")
        self.user = user_id
        self.say = (lambda *a: None) if quiet else print
        self.model = SentenceTransformer(MODEL_NAME)
        self.driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD),
                                           connection_timeout=3, max_transaction_retry_time=3)
        self.init_postgres()
        self.graph_ready = False

    # ---------------------------------------------------------------- setup
    def init_postgres(self):
        with psycopg.connect(ADMIN_DSN) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(7001)")            # two processes may start at once
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS episodes (
                    id UUID PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    embedding vector({EMBEDDING_DIM}) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp())""")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS facts (
                    id UUID PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    subject TEXT NOT NULL, subject_key TEXT NOT NULL,
                    predicate TEXT NOT NULL,
                    object TEXT NOT NULL, object_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('current', 'historical', 'tentative')),
                    supersedes UUID NULL, superseded_by UUID NULL,
                    source_episode UUID NULL REFERENCES episodes(id) ON DELETE SET NULL,
                    valid_from TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    valid_to TIMESTAMPTZ NULL)""")
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_current_fact
                ON facts (user_id, subject_key, predicate) WHERE status = 'current'""")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS outbox (
                    seq BIGSERIAL PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payload JSONB NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    applied_at TIMESTAMPTZ NULL,
                    attempts INT NOT NULL DEFAULT 0,
                    last_error TEXT NULL)""")
            conn.execute("CREATE INDEX IF NOT EXISTS episodes_user_idx ON episodes (user_id, created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (user_id, seq) WHERE applied_at IS NULL")
            # The app logs in as memory_app, which is not the table owner and not a superuser,
            # so row-level security applies to every query it runs.
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'memory_app'").fetchone():
                conn.execute(f"CREATE ROLE memory_app LOGIN PASSWORD '{APP_PASSWORD}' NOSUPERUSER NOBYPASSRLS")
            conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON episodes, facts, outbox TO memory_app")
            conn.execute("GRANT USAGE ON SEQUENCE outbox_seq_seq TO memory_app")
            for table in ("episodes", "facts", "outbox"):
                if conn.execute("SELECT 1 FROM pg_policies WHERE tablename=%s AND policyname='own_rows'",
                                (table,)).fetchone():
                    continue
                conn.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
                conn.execute(f"""CREATE POLICY own_rows ON {table} TO memory_app
                                 USING (user_id = current_setting('app.user_id', true))
                                 WITH CHECK (user_id = current_setting('app.user_id', true))""")
            conn.commit()

    def init_neo4j(self):
        if self.graph_ready:
            return
        with self.driver.session() as s:
            s.run("CREATE CONSTRAINT entity_uk IF NOT EXISTS FOR (e:Entity) REQUIRE e.uk IS UNIQUE")
            s.run("CREATE INDEX entity_user IF NOT EXISTS FOR (e:Entity) ON (e.user_id)")
            s.run("CREATE INDEX fact_id IF NOT EXISTS FOR ()-[r:FACT]-() ON (r.id)")
        self.graph_ready = True

    def pg(self):
        conn = psycopg.connect(APP_DSN)
        register_vector(conn)
        conn.execute("SELECT set_config('app.user_id', %s, false)", (self.user,))
        return conn

    def embed(self, text):
        return self.model.encode(text, normalize_embeddings=True, convert_to_numpy=True)

    # ---------------------------------------------------------------- write
    def teach(self, text, session_id):
        episode_id = uuid.uuid4()
        with self.pg() as conn:
            conn.execute("INSERT INTO episodes (id, user_id, session_id, content, embedding) VALUES (%s,%s,%s,%s,%s)",
                         (episode_id, self.user, session_id, text, self.embed(text)))
        self.say(f"[memory] Episode saved: {episode_id} (user={self.user}, session={session_id})")
        return episode_id

    def add_fact(self, subject, predicate, obj, source=None, tentative=False):
        subject, obj = subject.strip(), obj.strip()
        pkey = pred_key(predicate)
        if not subject or not pkey or not obj:
            raise ValueError("Subject, predicate, and object are required")
        skey, okey = key(subject), key(obj)
        status = "tentative" if tentative else "current"
        new_id, old = uuid.uuid4(), None
        text = f"{subject} {pkey.replace('_', ' ')} {obj}"
        with self.pg() as conn:
            # serialise writers of the same (user, subject, predicate); released at COMMIT
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{self.user}|{skey}|{pkey}",))
            if not tentative:
                old = conn.execute("""SELECT id, object_key FROM facts WHERE user_id=%s AND subject_key=%s
                                      AND predicate=%s AND status='current'""", (self.user, skey, pkey)).fetchone()
                if old and old[1] == okey:
                    self.say(f"[memory] Already current: ({subject}) -[{pkey}]-> ({obj})")
                    return old[0]
                if old:
                    conn.execute("""UPDATE facts SET status='historical', valid_to=clock_timestamp(), superseded_by=%s
                                    WHERE id=%s""", (new_id, old[0]))
            row = conn.execute("""INSERT INTO facts (id, user_id, subject, subject_key, predicate, object, object_key,
                                  status, supersedes, source_episode) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                                  RETURNING valid_from""",
                               (new_id, self.user, subject, skey, pkey, obj, okey, status, old and old[0],
                                source)).fetchone()
            event = {"id": str(new_id), "subject": subject, "skey": skey, "predicate": pkey, "object": obj,
                     "okey": okey, "status": status, "supersedes": str(old[0]) if old else None,
                     "source": str(source) if source else None, "valid_from": row[0].isoformat(),
                     "vec": [round(float(x), 6) for x in self.embed(text)]}
            conn.execute("INSERT INTO outbox (user_id, kind, payload) VALUES (%s, 'upsert_fact', %s)",
                         (self.user, json.dumps(event)))
        self.say(f"[memory] Fact saved: ({subject}) -[{pkey}]-> ({obj})" + ("  [tentative]" if tentative else ""))
        if old:
            self.say(f"[memory] Previous fact marked historical: {old[0]}")
        self.sync()
        return new_id

    # ---------------------------------------------------------------- outbox -> Neo4j
    def sync(self):
        """Apply this user's pending outbox events to Neo4j, oldest first. Safe to run again."""
        applied = 0
        with self.pg() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", ("sync|" + self.user,))
            rows = conn.execute("SELECT seq, kind, payload FROM outbox WHERE user_id=%s AND applied_at IS NULL "
                                "ORDER BY seq", (self.user,)).fetchall()
            for seq, kind, payload in rows:
                try:
                    self.init_neo4j()
                    with self.driver.session() as s:
                        s.execute_write(self._apply, kind, payload)
                except GRAPH_DOWN as ex:
                    conn.execute("UPDATE outbox SET attempts=attempts+1, last_error=%s WHERE seq=%s",
                                 (type(ex).__name__, seq))
                    conn.commit()
                    self.say(f"[memory] Graph unavailable: {len(rows) - applied} event(s) queued in the outbox")
                    return applied
                conn.execute("UPDATE outbox SET applied_at=clock_timestamp(), attempts=attempts+1 WHERE seq=%s",
                             (seq,))
                applied += 1
        if applied:
            self.say(f"[memory] Graph synced: {applied} event(s)")
        return applied

    def _apply(self, tx, kind, p):
        u = self.user
        if kind == "upsert_fact":
            tx.run("""
                MERGE (s:Entity {uk: $u + '|' + $skey}) ON CREATE SET s.user_id = $u, s.key = $skey
                SET s.name = $subject
                MERGE (o:Entity {uk: $u + '|' + $okey}) ON CREATE SET o.user_id = $u, o.key = $okey
                SET o.name = $object
                MERGE (s)-[r:FACT {id: $id}]->(o)
                ON CREATE SET r.user_id = $u, r.predicate = $predicate, r.status = $status,
                              r.isCurrent = ($status = 'current'), r.validFrom = datetime($valid_from),
                              r.source = $source, r.vec = $vec""", u=u, **p)
            if p["supersedes"]:
                tx.run("""MATCH ()-[old:FACT {id: $old}]->() WHERE old.user_id = $u
                          SET old.status = 'historical', old.isCurrent = false,
                              old.validTo = datetime($valid_from), old.supersededBy = $id""",
                       u=u, old=p["supersedes"], id=p["id"], valid_from=p["valid_from"])
        elif kind == "forget_user":
            tx.run("MATCH (e:Entity {user_id: $u}) DETACH DELETE e", u=u)

    # ---------------------------------------------------------------- read
    def _graph_candidates(self, question, history):
        q = re.sub(r"['’]s\b", "", question.lower())
        statuses = ["current", "tentative"] + (["historical"] if history else [])
        self.init_neo4j()
        with self.driver.session() as s:
            ents = s.run("MATCH (e:Entity {user_id: $u}) RETURN e.uk AS uk, e.key AS k", u=self.user).data()
            linked = [e["uk"] for e in ents if re.search(r"(?<![\w.])" + re.escape(e["k"]) + r"(?![\w])", q)]
            ret = ("RETURN DISTINCT s.name AS subject, r.predicate AS predicate, o.name AS object, r.id AS fact_id, "
                   "r.status AS status, r.source AS source, r.vec AS vec, hops")
            if linked:
                rows = s.run("""
                    MATCH (e:Entity) WHERE e.uk IN $linked
                    MATCH (s:Entity)-[r:FACT]->(o:Entity)
                    WHERE (s = e OR o = e) AND r.user_id = $u AND r.status IN $st
                    WITH s, r, o, 1 AS hops """ + ret + """
                    UNION
                    MATCH (e:Entity) WHERE e.uk IN $linked
                    MATCH (s:Entity)-[:FACT]->(e)
                    MATCH (s)-[r:FACT]->(o:Entity)
                    WHERE r.user_id = $u AND r.status IN $st AND o <> e
                    WITH s, r, o, 2 AS hops """ + ret,
                             linked=linked, u=self.user, st=statuses).data()
            else:                                        # nothing named: consider all of this user's facts
                rows = s.run("MATCH (s:Entity)-[r:FACT]->(o:Entity) WHERE r.user_id = $u AND r.status IN $st "
                             "WITH s, r, o, 1 AS hops " + ret, u=self.user, st=statuses).data()
        best = {}
        for r in rows:                                   # a fact reachable at 1 and 2 hops keeps the 1-hop row
            if r["fact_id"] not in best or r["hops"] < best[r["fact_id"]]["hops"]:
                best[r["fact_id"]] = r
        return list(best.values()), len(linked)

    def recall(self, question, k=5):
        history = bool(HISTORY_WORDS.search(question))
        qv = self.embed(question)
        try:
            cands, n_linked = self._graph_candidates(question, history)
            graph_ok = True
        except GRAPH_DOWN:
            cands, n_linked, graph_ok = [], 0, False
        for c in cands:
            c["score"] = float(np.dot(qv, np.array(c.pop("vec")))) - 0.05 * (c["hops"] - 1) \
                + (0.10 if history and c["status"] == "historical" else 0.0)
        cands.sort(key=lambda c: -c["score"])
        facts = [c for c in cands[:3] if c["score"] >= cands[0]["score"] - 0.05] if cands else []

        with self.pg() as conn:
            eps = conn.execute("""SELECT id::text, session_id, content, created_at, 1 - (embedding <=> %s) AS sim
                                  FROM episodes WHERE user_id=%s ORDER BY embedding <=> %s LIMIT %s""",
                               (qv, self.user, qv, max(k, 10))).fetchall()
            versions, source_row = [], None
            if facts:      # every version of the best fact's (subject, predicate), with the episode it came from
                top = facts[0]
                versions = conn.execute("""SELECT f.object, f.status, f.source_episode::text FROM facts f
                    JOIN facts t ON t.id = %s AND f.user_id = t.user_id AND f.subject_key = t.subject_key
                    AND f.predicate = t.predicate ORDER BY f.valid_from""", (top["fact_id"],)).fetchall()
                if top["source"] and top["source"] not in [e[0] for e in eps]:
                    source_row = conn.execute("""SELECT id::text, session_id, content, created_at,
                        1 - (embedding <=> %s) AS sim FROM episodes WHERE id=%s""", (qv, top["source"])).fetchone()
        if source_row:
            eps.append(source_row)
        replaced = {src for _, st, src in versions if st == "historical" and src}
        backing = {facts[0]["source"]} if facts and facts[0]["source"] else set()
        if history:
            backing |= replaced

        def order(e):
            if e[0] in backing:
                return 0
            if e[0] in replaced:
                return 2                                 # holds an answer that has since changed
            return 1
        eps = sorted(eps, key=lambda e: (order(e), -float(e[4])))[:k]
        episodes = [{"id": e[0], "session": e[1], "content": e[2], "created_at": e[3], "similarity": float(e[4]),
                     "tag": "SOURCE" if e[0] in backing else ("OUTDATED" if e[0] in replaced else "")} for e in eps]
        return {"question": question, "mode": "history" if history else "current", "graph_ok": graph_ok,
                "entities_linked": n_linked, "facts": facts, "versions": versions, "episodes": episodes}

    def context(self, question, k=5):
        r = self.recall(question, k)
        lines = [f"[MODE] {r['mode']}" + ("" if r["graph_ok"] else "   (graph unavailable: episodes only)"),
                 "", "[GRAPH FACTS]"]
        for f in r["facts"]:
            lines.append(f"- {f['subject']} --{f['predicate']}--> {f['object']}   [{f['status'].upper()}]")
        if not r["facts"]:
            lines.append("No matching graph facts found.")
        if len(r["versions"]) > 1:
            lines.append("  history: " + "  ->  ".join(f"{o} ({s})" for o, s, _ in r["versions"]))
        lines += ["", "[EPISODIC MEMORIES]"]
        for e in r["episodes"]:
            tag = {"SOURCE": "  [source of the fact above]", "OUTDATED": "  [OUTDATED: this answer changed later]"}
            lines.append(f"- session={e['session']} | similarity={e['similarity']:.3f}{tag.get(e['tag'], '')}")
            lines.append(f"  {e['content']}")
        return "\n".join(lines), r

    def ask(self, question, answer=False):
        text, r = self.context(question)
        print("\n========== RETRIEVED MEMORY ==========\n" + text + "\n[END MEMORY CONTEXT]")
        if answer:
            print("\n[ANSWER from local LLM]\n" + llm_answer(question, text))
        return r

    def fact_history(self, subject, predicate):
        with self.pg() as conn:
            rows = conn.execute("""SELECT f.id::text, f.object, f.status, f.valid_from, f.valid_to, e.session_id
                                   FROM facts f LEFT JOIN episodes e ON e.id = f.source_episode
                                   WHERE f.user_id=%s AND f.subject_key=%s AND f.predicate=%s ORDER BY f.valid_from""",
                                (self.user, key(subject), pred_key(predicate))).fetchall()
        print(f"\nHistory: {subject} / {pred_key(predicate)}")
        for fid, obj, status, vf, vt, sess in rows:
            print(f"- {status.upper()}: {obj} | from {vf:%Y-%m-%d %H:%M:%S}"
                  + (f" to {vt:%Y-%m-%d %H:%M:%S}" if vt else "") + f" | source={sess or '-'} | id={fid}")
        return rows

    def why(self, subject, predicate):
        """Why do you believe this? When did you learn it? Which conversation did it come from?"""
        with self.pg() as conn:
            row = conn.execute("""SELECT f.object, f.status, f.valid_from, e.session_id, e.content, f.subject
                                  FROM facts f LEFT JOIN episodes e ON e.id = f.source_episode
                                  WHERE f.user_id=%s AND f.subject_key=%s AND f.predicate=%s
                                  AND f.status IN ('current','tentative') ORDER BY f.valid_from DESC LIMIT 1""",
                               (self.user, key(subject), pred_key(predicate))).fetchone()
        if not row:
            print("No current belief.")
            return None
        obj, status, vf, sess, content, subject = row
        print(f"Belief : {subject} --{pred_key(predicate)}--> {obj}  [{status.upper()}]")
        print(f"Learned: {vf:%Y-%m-%d %H:%M:%S}")
        print(f"Source : {sess or 'no source episode recorded'}")
        if content:
            print(f"Said   : {content}")
        return row

    def forget_user(self):
        """Delete everything this user's memory holds, including the copies inside outbox events."""
        with self.pg() as conn:
            n_ep = conn.execute("DELETE FROM episodes WHERE user_id=%s", (self.user,)).rowcount
            n_f = conn.execute("DELETE FROM facts WHERE user_id=%s", (self.user,)).rowcount
            conn.execute("DELETE FROM outbox WHERE user_id=%s", (self.user,))
            conn.execute("INSERT INTO outbox (user_id, kind, payload) VALUES (%s, 'forget_user', '{}')", (self.user,))
        self.sync()
        with self.pg() as conn:
            conn.execute("DELETE FROM outbox WHERE user_id=%s AND applied_at IS NOT NULL", (self.user,))
        self.say(f"[memory] Forgot user {self.user}: {n_ep} episodes, {n_f} facts, graph nodes removed")
        return n_ep, n_f

    def close(self):
        self.driver.close()


def llm_answer(question, context, model=None):
    """Optional: ask a local Ollama model to answer from the retrieved memory only."""
    import urllib.request
    prompt = ("Answer the question using only the memory below. Prefer CURRENT graph facts over old episodes. "
              "If the memory does not contain the answer, say you do not know. Answer in one short sentence.\n\n"
              f"MEMORY:\n{context}\n\nQUESTION: {question}")
    body = json.dumps({"model": model or os.getenv("OLLAMA_MODEL", "qwen3:8b"), "prompt": prompt, "stream": False,
                       "think": False, "options": {"temperature": 0, "seed": 7}}).encode()
    req = urllib.request.Request(os.getenv("OLLAMA_URL", "http://127.0.0.1:11434") + "/api/generate", body,
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.loads(resp.read())["response"].strip()


def main():
    parser = argparse.ArgumentParser(description="JK MemoryGraph V2 long-term memory POC")
    parser.add_argument("--user", required=True, help="whose memory (every read and write is scoped to it)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("teach"); p.add_argument("--session", required=True); p.add_argument("--text", required=True)
    p = sub.add_parser("fact")
    for a in ("--subject", "--predicate", "--object"):
        p.add_argument(a, required=True)
    p.add_argument("--source", help="episode id the fact came from"); p.add_argument("--tentative", action="store_true")
    p = sub.add_parser("ask"); p.add_argument("--question", required=True); p.add_argument("--answer", action="store_true")
    for name in ("history", "why"):
        p = sub.add_parser(name); p.add_argument("--subject", required=True); p.add_argument("--predicate", required=True)
    sub.add_parser("sync"); sub.add_parser("forget-user")
    args = parser.parse_args()
    print("[memory] Loading embedding model...")
    engine = MemoryEngine(args.user)
    try:
        if args.command == "teach":
            engine.teach(args.text, args.session)
        elif args.command == "fact":
            engine.add_fact(args.subject, args.predicate, args.object, args.source, args.tentative)
        elif args.command == "ask":
            engine.ask(args.question, args.answer)
        elif args.command == "history":
            engine.fact_history(args.subject, args.predicate)
        elif args.command == "why":
            engine.why(args.subject, args.predicate)
        elif args.command == "sync":
            print(f"[memory] applied {engine.sync()} event(s)")
        elif args.command == "forget-user":
            engine.forget_user()
    finally:
        engine.close()


if __name__ == "__main__":
    main()
