"""External metadata receipts; never opens a Catalog for writing or downloads raw data."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import time
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .adapters.common import parse_records, parse_tab_blocks

BASE = "https://www.metabolomicsworkbench.org"
MAX_BYTES = 64 * 1024 * 1024


def source_url(kind: str, identifier: str) -> str:
    pattern = r"AN\d+" if kind == "mwtab" else r"ST\d+"
    if not re.fullmatch(pattern, identifier):
        raise ValueError(f"Invalid {kind} identifier: {identifier!r}")
    if kind == "mwtab":
        return f"{BASE}/rest/study/analysis_id/{identifier}/mwtab/txt"
    if kind == "summary":
        return f"{BASE}/rest/study/study_id/{identifier}/summary/json"
    if kind == "detail":
        return f"{BASE}/data/DRCCMetadata.php?Mode=Study&StudyID={identifier}"
    raise ValueError(f"Unknown metadata source kind: {kind}")


def parse_mwtab(text: str) -> dict[str, Any]:
    """Keep repeated/wrapped fields and sample factors; never parse spectral abundance tables."""
    fields: dict[str, list[str]] = {}
    samples = []
    for line in text.splitlines():
        cells = line.split("\t")
        key = cells[0].strip()
        if key == "SUBJECT_SAMPLE_FACTORS" and len(cells) >= 4:
            samples.append({"subject": cells[1], "sample": cells[2], "factors": cells[3],
                            "additional": "\t".join(cells[4:])})
        elif re.fullmatch(r"(?:CH|MS|SU|ST):[A-Z0-9_]+", key) and len(cells) >= 2:
            fields.setdefault(key, []).append("\t".join(cells[1:]).strip())
    identity = {}
    for key in ("ANALYSIS_ID", "STUDY_ID"):
        match = re.search(rf"\b{key}:(\w+)", text[:2000])
        if match:
            identity[key] = match.group(1)
    return {"identity": identity, "fields": fields, "samples": samples}


class SourceStore:
    """Content-addressed gzip objects and durable per-URL receipts outside the live DB.

    Successful responses are immutable and hash checked before reuse. Missing receipts may be
    retried on the next collection; corrupt cached responses fail closed, never silently refetch.
    """

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _receipt_path(self, url: str) -> Path:
        key = hashlib.sha256(url.encode()).hexdigest()
        return self.root / "receipts" / f"{key}.json"

    def read(self, kind: str, identifier: str) -> dict[str, Any] | None:
        url = source_url(kind, identifier)
        path = self._receipt_path(url)
        if not path.is_file():
            return None
        receipt = json.loads(path.read_text(encoding="utf-8"))
        digest = receipt["sha256"]
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or receipt["url"] != url:
            raise ValueError("Invalid source receipt")
        data = gzip.decompress((self.root / "objects" / f"{digest}.gz").read_bytes())
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Source hash mismatch for {kind}/{identifier}")
        return {**receipt, "text": data.decode("utf-8-sig")}

    @contextmanager
    def collection_lock(self) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        lock = self.root / "collection.lock"
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError as error:
            raise RuntimeError("Source store is locked; check the other collector before removing its lock") from error
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(str(os.getpid()))
            yield
        finally:
            lock.unlink()

    def fetch(self, kind: str, identifier: str) -> bool:
        """Fetch one allowlisted metadata URL. Caller must hold collection_lock()."""
        if self.read(kind, identifier) is not None:
            return False
        url = source_url(kind, identifier)
        stamp = self.root / "last-request.txt"
        last = float(stamp.read_text()) if stamp.exists() else 0.0
        time.sleep(max(0.0, 1.0 - (time.time() - last)))
        _atomic(stamp, str(time.time()).encode())
        request = urllib.request.Request(url, headers={"User-Agent": "MS-DIAL-Catalog-metadata/0.7.1"})
        with urllib.request.urlopen(request, timeout=90) as response:
            if response.geturl() != url:
                raise ValueError("Unexpected metadata redirect; response was not cached")
            data = response.read(MAX_BYTES + 1)
            content_type = response.headers.get("Content-Type", "")
        if len(data) > MAX_BYTES:
            raise ValueError("Metadata response exceeds size limit")
        text = data.decode("utf-8-sig")
        licence: dict[str, Any] = {}
        if kind == "mwtab":
            parsed = parse_mwtab(text)
            if parsed["identity"].get("ANALYSIS_ID") != identifier:
                raise ValueError("mwTab response does not identify the requested analysis")
        elif kind == "summary":
            rows = parse_records(text) if text.lstrip().startswith(("{", "[")) else parse_tab_blocks(text)
            if not any(str(row.get("study_id", "")).upper() == identifier for row in rows):
                raise ValueError("Summary response does not identify the requested study")
            licence = {key: row[key] for row in rows for key in ("license", "license_url") if key in row}
        elif "<html" not in text.casefold() or identifier not in text:
            raise ValueError("Study detail response is not a study HTML page")
        digest = hashlib.sha256(data).hexdigest()
        object_path = self.root / "objects" / f"{digest}.gz"
        if not object_path.exists():
            _atomic(object_path, gzip.compress(data, mtime=0))
        receipt = {"schema": "catalog-source.v1", "kind": kind, "identifier": identifier,
                   "url": url, "sha256": digest, "bytes": len(data), "content_type": content_type,
                   "retrieved_at": datetime.now(timezone.utc).isoformat(), "license": licence}
        _atomic(self._receipt_path(url), json.dumps(receipt, ensure_ascii=False, indent=2).encode())
        return True

    def overlay(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Attach verified sources to a copy for offline classification, without changing identity."""
        if payload.get("repository") != "metabolomics_workbench":
            return payload
        metadata = dict(payload.get("repository_metadata") or {})
        sources: dict[str, Any] = {"mwtab": {}}
        for analysis in metadata.get("analysis") or []:
            identifier = str(analysis.get("analysis_id") or "")
            if re.fullmatch(r"AN\d+", identifier):
                record = self.read("mwtab", identifier)
                if record:
                    sources["mwtab"][identifier] = record
        accession = str(payload.get("accession") or "")
        if re.fullmatch(r"ST\d+", accession):
            for kind in ("summary", "detail"):
                if record := self.read(kind, accession):
                    sources[kind] = record
        metadata["stored_sources"] = sources
        return {**payload, "repository_metadata": metadata}


def _atomic(path: Path, data: bytes) -> None:
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".source-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def collect_workbench(database: str | Path, directory: str | Path, *, limit: int = 1,
                      accessions: list[str] | None = None,
                      progress: Callable[[str], None] | None = None) -> dict[str, Any]:
    """A bounded, resumable source-only crawl. Database opened exclusively in read-only mode."""
    from .classification.report import _payload, open_read_only

    if limit < 1:
        raise ValueError("limit must be positive")
    store = SourceStore(directory)
    summary: dict[str, Any] = {"fetched": 0, "cached": 0, "failures": [], "studies": 0}
    connection = open_read_only(database)
    try:
        studies = list(connection.execute(
            "SELECT study_id, accession FROM study WHERE repository = ? ORDER BY accession",
            ("metabolomics_workbench",)))
        selected = set(accessions or [])
        missing = selected - {row["accession"] for row in studies}
        if missing:
            raise ValueError("Accessions not present in this Catalog: " + ", ".join(sorted(missing)))
        studies = [row for row in studies if not selected or row["accession"] in selected][:limit]
        with store.collection_lock():
            for row in studies:
                payload = _payload(connection, row["study_id"])
                analyses = (payload.get("repository_metadata") or {}).get("analysis") or []
                requests = [("summary", row["accession"]), ("detail", row["accession"])]
                requests += [("mwtab", str(item.get("analysis_id") or "")) for item in analyses]
                for kind, identifier in dict.fromkeys(requests):
                    if progress:
                        progress(f"{row['accession']}: {kind} {identifier}")
                    try:
                        fetched = store.fetch(kind, identifier)
                        summary["fetched" if fetched else "cached"] += 1
                    except Exception as error:
                        summary["failures"].append({"kind": kind, "identifier": identifier,
                                                    "error": str(error)})
                summary["studies"] += 1
                _atomic(store.root / "collection-summary.json", json.dumps(summary, indent=2).encode())
    finally:
        connection.close()
    return summary
