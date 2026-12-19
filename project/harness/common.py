"""Shared helpers for the test harness: load an app.py as a module, reset the two databases, run Cypher/SQL,
stop/start containers. Everything runs on this machine against the project's own containers only."""
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
RESULTS = PROJECT.parent / "results"
os.environ.setdefault("PG_DSN", "postgresql://memoryuser:memorypass@localhost:55432/memorydb")
os.environ.setdefault("HF_HUB_OFFLINE", "1")


def load_app(folder="jk-memorygraph-fixed", name="app.py"):
    path = PROJECT / folder / name
    spec = importlib.util.spec_from_file_location(f"{folder.replace('-', '_')}_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sh(*cmd, check=True):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"{cmd}: {r.stderr.strip()}")
    return r.stdout


def reset():
    sh(str(PROJECT / "harness" / "reset_dbs.sh"))


def compose(*args):
    return sh("docker", "compose", "-p", "jk-memorygraph", "-f", str(PROJECT / "compose.localhost.yml"), *args)


def wait_ready(timeout=120):
    t0 = time.time()
    while time.time() - t0 < timeout:
        ok_pg = subprocess.run(["docker", "exec", "jk-memory-postgres", "pg_isready", "-U", "memoryuser", "-d",
                                "memorydb"], capture_output=True).returncode == 0
        ok_neo = subprocess.run(["docker", "exec", "jk-memory-neo4j", "cypher-shell", "-u", "neo4j", "-p",
                                 "memorypass123", "RETURN 1"], capture_output=True).returncode == 0
        if ok_pg and ok_neo:
            return round(time.time() - t0, 1)
        time.sleep(1)
    raise TimeoutError("databases not ready")


def cypher(q):
    out = sh("docker", "exec", "jk-memory-neo4j", "cypher-shell", "-u", "neo4j", "-p", "memorypass123",
             "--format", "plain", q)
    lines = [ln for ln in out.strip().splitlines()]
    return lines


def sql(q):
    out = sh("docker", "exec", "jk-memory-postgres", "psql", "-U", "memoryuser", "-d", "memorydb", "-tA", "-F",
             "|", "-c", q)
    return [ln.split("|") for ln in out.strip().splitlines() if ln]


def save(name, obj):
    RESULTS.mkdir(exist_ok=True)
    p = RESULTS / name
    p.write_text(json.dumps(obj, indent=2, default=str))
    print(f"wrote {p.relative_to(PROJECT.parent)}")
    return p


def quiet(fn, *a, **kw):
    """call fn with stdout captured (the app prints a lot); returns (result, printed_text)"""
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        r = fn(*a, **kw)
    return r, buf.getvalue()


def stamp():
    return time.strftime("%Y-%m-%d %H:%M:%S")


if __name__ == "__main__":
    print(wait_ready())
    sys.exit(0)
