"""Event store: one JSONL(.gz) file per UTC day, time-ordered. Same schema feeds replay, paper and live.
gzip files are appended as extra gzip members, so a restarted recorder just keeps appending."""
from __future__ import annotations
import glob, gzip, json, os, datetime as dt


class DayWriter:
    def __init__(self, directory, compress=False):
        self.dir, self.compress = directory, compress
        os.makedirs(directory, exist_ok=True)
        self._day, self._f = None, None

    def write(self, ev):
        day = dt.datetime.fromtimestamp(ev["t"], dt.timezone.utc).strftime("%Y-%m-%d")
        if day != self._day:
            self.close()
            self._day = day
            name = os.path.join(self.dir, f"events-{day}.jsonl" + (".gz" if self.compress else ""))
            self._f = (gzip.open(name, "at", compresslevel=3, encoding="utf-8") if self.compress
                       else open(name, "a", buffering=1 << 16, encoding="utf-8"))
        self._f.write(json.dumps(ev, separators=(",", ":")) + "\n")

    def flush(self):
        if self._f:
            self._f.flush()

    def close(self):
        if self._f:
            self._f.close()
            self._f = None


def _files(directory):
    """Time-ordered file list; a day present both plain and gz is read plain first then gz."""
    paths = glob.glob(os.path.join(directory, "events-*.jsonl")) + glob.glob(os.path.join(directory, "events-*.jsonl.gz"))
    return sorted(paths, key=lambda p: (os.path.basename(p).split(".")[0], p.endswith(".gz")))


def iter_events(directory):
    for path in _files(directory):
        op = gzip.open if path.endswith(".gz") else open
        with op(path, "rt", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    yield json.loads(line)


def compress_dir(directory):
    """gzip every plain events file. Written to a temp file, read back and line-count verified, then moved
    into place (appended as a gzip member if a .gz for that day already exists) and only then is the
    original removed. Safe to re-run after an interruption."""
    out = []
    for path in sorted(glob.glob(os.path.join(directory, "events-*.jsonl"))):
        gz, tmp = path + ".gz", path + ".gz.tmp"
        n = 0
        with open(path, "rt", encoding="utf-8") as f, gzip.open(tmp, "wt", compresslevel=6, encoding="utf-8") as g:
            for line in f:
                g.write(line); n += 1
        with gzip.open(tmp, "rt", encoding="utf-8") as g:
            m = sum(1 for _ in g)
        if m != n:
            os.remove(tmp)
            raise RuntimeError(f"verification failed for {path}: {m} != {n} lines; original kept")
        before, after = os.path.getsize(path), os.path.getsize(tmp)
        if os.path.exists(gz):
            with open(gz, "ab") as a, open(tmp, "rb") as b:
                a.write(b.read())
            os.remove(tmp)
        else:
            os.replace(tmp, gz)
        os.remove(path)
        out.append((os.path.basename(path), n, before, after))
    return out


def stats(directory, limit=None):
    from collections import Counter
    c, size = Counter(), 0
    for p in _files(directory):
        size += os.path.getsize(p)
    for i, ev in enumerate(iter_events(directory)):
        if limit and i >= limit:
            break
        c[(ev["k"], ev.get("src", ""))] += 1
    return c, size
