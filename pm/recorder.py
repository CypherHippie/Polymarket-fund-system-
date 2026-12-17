"""Event store: one JSONL file per UTC day, time-ordered. Same schema feeds replay, paper and live."""
from __future__ import annotations
import glob, json, os, datetime as dt


class DayWriter:
    def __init__(self, directory):
        self.dir = directory
        os.makedirs(directory, exist_ok=True)
        self._day, self._f = None, None

    def write(self, ev):
        day = dt.datetime.fromtimestamp(ev["t"], dt.timezone.utc).strftime("%Y-%m-%d")
        if day != self._day:
            if self._f:
                self._f.close()
            self._day = day
            self._f = open(os.path.join(self.dir, f"events-{day}.jsonl"), "a", buffering=1 << 16)
        self._f.write(json.dumps(ev, separators=(",", ":")) + "\n")

    def flush(self):
        if self._f:
            self._f.flush()

    def close(self):
        if self._f:
            self._f.close()
            self._f = None


def iter_events(directory):
    for path in sorted(glob.glob(os.path.join(directory, "events-*.jsonl"))):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line:
                    yield json.loads(line)
