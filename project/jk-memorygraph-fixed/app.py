import argparse
import os
import re
import uuid

import psycopg
from pgvector.psycopg import register_vector
from neo4j import GraphDatabase
from sentence_transformers import SentenceTransformer

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
EMBEDDING_DIM = 384

PG_DSN = os.getenv(
    "PG_DSN",
    "postgresql://memoryuser:memorypass@localhost:5432/memorydb",
)
NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "memorypass123")


class MemoryEngine:
    def __init__(self):
        print("[memory] Loading embedding model...")
        self.model = SentenceTransformer(MODEL_NAME)
        self.driver = GraphDatabase.driver(
            NEO4J_URI,
            auth=(NEO4J_USER, NEO4J_PASSWORD),
        )
        self.init_postgres()
        self.init_neo4j()

    def pg(self):
        conn = psycopg.connect(PG_DSN)
        register_vector(conn)
        return conn

    def init_postgres(self):
        with psycopg.connect(PG_DSN) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS episodes (
                    id UUID PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    content TEXT NOT NULL,
                    embedding vector({EMBEDDING_DIM}) NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS facts (
                    id UUID PRIMARY KEY,
                    subject TEXT NOT NULL,
                    predicate TEXT NOT NULL,
                    object TEXT NOT NULL,
                    is_current BOOLEAN NOT NULL DEFAULT TRUE,
                    supersedes UUID NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS one_current_fact
                ON facts (lower(subject), lower(predicate))
                WHERE is_current = TRUE
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS episodes_created_at_idx
                ON episodes (created_at DESC)
                """
            )
            conn.commit()

    def init_neo4j(self):
        with self.driver.session() as session:
            session.run(
                "CREATE CONSTRAINT entity_name IF NOT EXISTS "
                "FOR (e:Entity) REQUIRE e.name IS UNIQUE"
            )

    def embed(self, text):
        vector = self.model.encode(
            text,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )
        # FIX 2: keep the numpy array. register_vector() sends it as a pgvector value; a Python list is sent as
        # double precision[], which INSERT casts to vector but the <=> operator in search_episodes rejects.
        return vector

    def teach(self, text, session_id):
        episode_id = uuid.uuid4()
        vector = self.embed(text)
        with self.pg() as conn:
            conn.execute(
                """
                INSERT INTO episodes (id, session_id, content, embedding)
                VALUES (%s, %s, %s, %s)
                """,
                (episode_id, session_id, text, vector),
            )
            conn.commit()
        print(f"[memory] Episode saved: {episode_id}")
        print(f"[memory] Session: {session_id}")
        return episode_id

    def add_fact(self, subject, predicate, obj):
        subject = subject.strip()
        predicate = predicate.strip()
        obj = obj.strip()
        if not subject or not predicate or not obj:
            raise ValueError("Subject, predicate, and object are required")

        new_id = uuid.uuid4()
        old_id = None

        # PostgreSQL keeps the version history and is authoritative here.
        with self.pg() as conn:
            row = conn.execute(
                """
                SELECT id
                FROM facts
                WHERE lower(subject) = lower(%s)
                  AND lower(predicate) = lower(%s)
                  AND is_current = TRUE
                FOR UPDATE
                """,
                (subject, predicate),
            ).fetchone()

            if row:
                old_id = row[0]
                conn.execute(
                    "UPDATE facts SET is_current = FALSE WHERE id = %s",
                    (old_id,),
                )

            conn.execute(
                """
                INSERT INTO facts
                    (id, subject, predicate, object, is_current, supersedes)
                VALUES (%s, %s, %s, %s, TRUE, %s)
                """,
                (new_id, subject, predicate, obj, old_id),
            )
            conn.commit()

        # Neo4j is a graph projection. A production system should replay
        # failed updates using an outbox and idempotent background worker.
        with self.driver.session() as session:
            session.run(
                """
                MERGE (s:Entity {name: $subject})
                WITH s  // FIX 1: Neo4j 5 requires WITH between MERGE and MATCH
                MATCH (s)-[old:FACT {predicate: $predicate}]->()
                WHERE old.isCurrent = true
                SET old.isCurrent = false,
                    old.validTo = datetime()
                """,
                subject=subject,
                predicate=predicate,
            )
            session.run(
                """
                MERGE (s:Entity {name: $subject})
                MERGE (o:Entity {name: $object})
                CREATE (s)-[:FACT {
                    id: $fact_id,
                    predicate: $predicate,
                    isCurrent: true,
                    createdAt: datetime()
                }]->(o)
                """,
                subject=subject,
                object=obj,
                predicate=predicate,
                fact_id=str(new_id),
            )

        print(f"[memory] Fact saved: ({subject}) -[{predicate}]-> ({obj})")
        if old_id:
            print(f"[memory] Previous fact marked historical: {old_id}")
        return new_id

    def search_episodes(self, question, limit=5):
        vector = self.embed(question)
        with self.pg() as conn:
            rows = conn.execute(
                """
                SELECT id::text, session_id, content, created_at,
                       1 - (embedding <=> %s) AS similarity
                FROM episodes
                ORDER BY embedding <=> %s
                LIMIT %s
                """,
                (vector, vector, limit),
            ).fetchall()
        return rows

    def search_graph(self, question, limit=10):
        stop_words = {
            "what", "which", "when", "where", "who", "does", "did",
            "the", "and", "for", "with", "about", "tell", "show",
            "remember", "current", "now", "please", "is", "are",
            "was", "were", "my", "me", "i", "we", "our", "their",
            "from", "that", "this", "have", "has", "had",
        }
        terms = [
            word.lower()
            for word in re.findall(r"[A-Za-z0-9_-]+", question)
            if word.lower() not in stop_words and len(word) > 2
        ]

        with self.driver.session() as session:
            result = session.run(
                """
                MATCH (s:Entity)-[r:FACT]->(o:Entity)
                WHERE r.isCurrent = true
                  AND any(term IN $terms WHERE
                      toLower(s.name) CONTAINS term OR
                      toLower(o.name) CONTAINS term OR
                      toLower(r.predicate) CONTAINS term)
                RETURN s.name AS subject,
                       r.predicate AS predicate,
                       o.name AS object,
                       r.id AS fact_id
                LIMIT $limit
                """,
                terms=terms,
                limit=limit,
            )
            return [record.data() for record in result]

    def ask(self, question):
        episodes = self.search_episodes(question)
        facts = self.search_graph(question)

        print("\n========== RETRIEVED MEMORY ==========")
        print("\n[GRAPH FACTS]")
        if not facts:
            print("No matching graph facts found.")
        for fact in facts:
            print(
                f"- {fact['subject']} --{fact['predicate']}--> "
                f"{fact['object']}"
            )

        print("\n[EPISODIC MEMORIES]")
        if not episodes:
            print("No episodic memories found.")
        for row in episodes:
            episode_id, session_id, content, created_at, score = row
            print(f"- session={session_id} | similarity={float(score):.3f}")
            print(f"  {content}")

        print("\n[END MEMORY CONTEXT]")
        print(
            "This is retrieved evidence, not a generated answer. "
            "Pass it to an LLM agent for grounded response generation."
        )

    def fact_history(self, subject, predicate):
        with self.pg() as conn:
            rows = conn.execute(
                """
                SELECT id::text, object, is_current, created_at, supersedes
                FROM facts
                WHERE lower(subject) = lower(%s)
                  AND lower(predicate) = lower(%s)
                ORDER BY created_at
                """,
                (subject, predicate),
            ).fetchall()

        print(f"\nHistory: {subject} / {predicate}")
        for row in rows:
            fact_id, obj, current, created_at, supersedes = row
            status = "CURRENT" if current else "HISTORICAL"
            print(f"- {status}: {obj} | {created_at} | id={fact_id}")

    def close(self):
        self.driver.close()


def main():
    parser = argparse.ArgumentParser(
        description="JK MemoryGraph long-term memory POC"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    teach_parser = sub.add_parser("teach")
    teach_parser.add_argument("--session", required=True)
    teach_parser.add_argument("--text", required=True)

    fact_parser = sub.add_parser("fact")
    fact_parser.add_argument("--subject", required=True)
    fact_parser.add_argument("--predicate", required=True)
    fact_parser.add_argument("--object", required=True)

    ask_parser = sub.add_parser("ask")
    ask_parser.add_argument("--question", required=True)

    history_parser = sub.add_parser("history")
    history_parser.add_argument("--subject", required=True)
    history_parser.add_argument("--predicate", required=True)

    args = parser.parse_args()
    engine = MemoryEngine()
    try:
        if args.command == "teach":
            engine.teach(args.text, args.session)
        elif args.command == "fact":
            engine.add_fact(args.subject, args.predicate, args.object)
        elif args.command == "ask":
            engine.ask(args.question)
        elif args.command == "history":
            engine.fact_history(args.subject, args.predicate)
    finally:
        engine.close()


if __name__ == "__main__":
    main()
