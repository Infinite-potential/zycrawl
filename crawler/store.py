"""Output folder: pages/, manifest.jsonl, report.json, plus state.json for resuming.

Crash safety: a page is written to a temp file and renamed, then its manifest line is
appended and flushed. If the process dies between the two, the page is simply fetched
again next time; a manifest line never points at a half-written file.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
from urllib.parse import urlsplit


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def page_filename(canonical_url: str) -> str:
    parts = urlsplit(canonical_url)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", (parts.path + ("-" + parts.query if parts.query else ""))).strip("-")
    digest = hashlib.sha1(canonical_url.encode()).hexdigest()[:12]
    return f"{(slug or 'index')[:80]}-{digest}.html"


class Store:
    def __init__(self, out_dir: str | Path):
        self.out = Path(out_dir)
        self.pages = self.out / "pages"
        self.pages.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.out / "manifest.jsonl"
        self.state_path = self.out / "state.json"
        self.report_path = self.out / "report.json"
        self._lock = threading.Lock()
        self.records: dict[str, dict] = {}
        self._load_manifest()
        self._fh = open(self.manifest_path, "a", encoding="utf-8")

    def _load_manifest(self) -> None:
        if not self.manifest_path.exists():
            return
        with open(self.manifest_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue   # torn last line after a crash
                self.records[rec["url"]] = rec

    def save_page(self, canonical_url: str, body: bytes) -> tuple[str, str]:
        name = page_filename(canonical_url)
        _atomic_write(self.pages / name, body)
        return name, hashlib.sha256(body).hexdigest()

    def read_page(self, name: str) -> bytes | None:
        try:
            return (self.pages / name).read_bytes()
        except OSError:
            return None

    def record(self, rec: dict) -> None:
        with self._lock:
            self.records[rec["url"]] = rec
            self._fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self._fh.flush()

    def load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def save_state(self, state: dict) -> None:
        _atomic_write(self.state_path, json.dumps(state, indent=2).encode())

    def write_report(self, report: dict) -> None:
        _atomic_write(self.report_path, json.dumps(report, indent=2).encode())

    def close(self, compact: bool = True) -> None:
        """Rewrite the manifest with one line per URL (the latest attempt)."""
        with self._lock:
            self._fh.close()
            if compact:
                data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self.records.values())
                _atomic_write(self.manifest_path, data.encode("utf-8"))
