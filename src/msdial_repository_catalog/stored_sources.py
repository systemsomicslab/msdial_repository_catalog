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


class SourceValidationError(ValueError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def _open_metadata(request, *, timeout):
    # Following a redirect would issue a second request outside the rate limiter.
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout)


def validate_source(kind: str, identifier: str, text: str) -> dict[str, Any]:
    if kind == "mwtab":
        parsed = parse_mwtab(text)
        if parsed.get('identity_conflicts'):
            raise SourceValidationError('mwTab response has conflicting identity headers')
        stated = parsed['identity'].get('ANALYSIS_ID')
        legacy = (stated is None and text.startswith('#METABOLOMICS WORKBENCH ')
                  and re.search(r'\bDATATRACK_ID\s*:\s*\d+', text[:2000])
                  and 'ST:STUDY_TITLE' in parsed['fields']
                  and re.search(r'(?m)^(?:MS|CH|NM|NMR):[A-Z_]+\s*\t', text))
        if stated != identifier and not legacy:
            raise SourceValidationError("mwTab response does not identify the requested analysis")
    elif kind == "summary":
        rows = parse_records(text) if text.lstrip().startswith(("{", "[")) else parse_tab_blocks(text)
        if not any(str(row.get("study_id", "")).upper() == identifier for row in rows):
            raise SourceValidationError("Summary response does not identify the requested study")
        return {key: row[key] for row in rows for key in ("license", "license_url") if key in row}
    elif "<html" not in text.casefold() or identifier not in text:
        raise SourceValidationError("Study detail response is not a study HTML page")
    return {}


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
    identity, conflicts = {}, {}
    for key in ("ANALYSIS_ID", "STUDY_ID"):
        values = list(dict.fromkeys(re.findall(rf"\b{key}\s*:\s*(\w+)", text[:2000])))
        if values:
            identity[key] = values[0]
        if len(values) > 1:
            conflicts[key] = values
    return {"identity": identity, "identity_conflicts": conflicts, "fields": fields, "samples": samples}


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
        record = self.read_raw(kind, identifier)
        if record is not None:
            validate_source(kind, identifier, record['text'])
            if kind == 'mwtab':
                record['current_identity_binding'] = ('response-analysis-id'
                    if parse_mwtab(record['text'])['identity'].get('ANALYSIS_ID')
                    else 'request-analysis-url; legacy header lacks analysis ID')
        return record

    def read_raw(self, kind: str, identifier: str) -> dict[str, Any] | None:
        """Verified bytes, including unusable responses retained for offline investigation."""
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

    def fetch(self, kind: str, identifier: str, *, retry_invalid: bool = False) -> bool:
        """Fetch one allowlisted metadata URL. Caller must hold collection_lock()."""
        try:
            if self.read(kind, identifier) is not None:
                return False
        except SourceValidationError:
            if not retry_invalid:
                raise
        url = source_url(kind, identifier)
        stamp = self.root / "last-request.txt"
        last = float(stamp.read_text()) if stamp.exists() else 0.0
        time.sleep(max(0.0, 1.0 - (time.time() - last)))
        _atomic(stamp, str(time.time()).encode())
        request = urllib.request.Request(url, headers={"User-Agent": "MS-DIAL-Catalog-metadata/0.7.1"})
        with _open_metadata(request, timeout=90) as response:
            if response.geturl() != url:
                raise ValueError("Unexpected metadata redirect; response was not cached")
            data = response.read(MAX_BYTES + 1)
            content_type = response.headers.get("Content-Type", "")
        if len(data) > MAX_BYTES:
            raise ValueError("Metadata response exceeds size limit")
        text = data.decode("utf-8-sig")
        error = None
        try:
            licence = validate_source(kind, identifier, text)
        except SourceValidationError as failure:
            licence, error = {}, failure
        digest = hashlib.sha256(data).hexdigest()
        object_path = self.root / "objects" / f"{digest}.gz"
        if not object_path.exists():
            _atomic(object_path, gzip.compress(data, mtime=0))
        receipt = {"schema": "catalog-source.v1", "kind": kind, "identifier": identifier,
                   "url": url, "sha256": digest, "bytes": len(data), "content_type": content_type,
                   "retrieved_at": datetime.now(timezone.utc).isoformat(), "license": licence,
                   "retrieval_validation_error": str(error) if error else None}
        if kind == 'mwtab':
            receipt['identity_binding'] = ('response-analysis-id' if parse_mwtab(text)['identity'].get('ANALYSIS_ID')
                                           else 'request-analysis-url; legacy header lacks analysis ID')
        _atomic(self._receipt_path(url), json.dumps(receipt, ensure_ascii=False, indent=2).encode())
        if error is not None:
            raise error
        return True

    def overlay(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Attach verified sources to a copy for offline classification, without changing identity."""
        if payload.get("repository") != "metabolomics_workbench":
            return payload
        metadata = dict(payload.get("repository_metadata") or {})
        sources: dict[str, Any] = {"mwtab": {}}
        errors = []
        def read(kind, identifier):
            try:
                return self.read(kind, identifier)
            except SourceValidationError as error:
                errors.append({'kind': kind, 'identifier': identifier, 'error': str(error)})
                return None
        for analysis in metadata.get("analysis") or []:
            identifier = str(analysis.get("analysis_id") or "")
            if re.fullmatch(r"AN\d+", identifier):
                record = read("mwtab", identifier)
                if record:
                    response_study = parse_mwtab(record['text'])['identity'].get('STUDY_ID')
                    if response_study and response_study != payload.get('accession'):
                        errors.append({'kind': 'mwtab', 'identifier': identifier,
                            'error': 'mwTab study ID differs from the requesting study: ' + response_study})
                    else:
                        sources["mwtab"][identifier] = record
        accession = str(payload.get("accession") or "")
        if re.fullmatch(r"ST\d+", accession):
            for kind in ("summary", "detail"):
                if record := read(kind, accession):
                    sources[kind] = record
        metadata["stored_sources"] = sources
        metadata["stored_source_errors"] = errors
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


def retry_invalid_sources(source_directory, output_directory, *, progress=None):
    """Retry each validation-rejected response once in a NEW store; preserve the original store."""
    import shutil

    source = SourceStore(source_directory)
    output = Path(output_directory)
    if (source.root/'collection.lock').exists():
        raise RuntimeError('The input source store is still being collected')
    output.mkdir(parents=True, exist_ok=False)
    def link_or_copy(source_path, destination):
        # Cached objects are immutable; receipts are replaced atomically, never edited in place.
        # Sharing their initial bytes cannot change the original when a retry replaces a receipt.
        try:
            os.link(source_path,destination)
        except OSError:
            shutil.copy2(source_path,destination)
        return destination
    for name in ('objects', 'receipts'):
        shutil.copytree(source.root/name, output/name, copy_function=link_or_copy)
    store = SourceStore(output)
    result = {'attempted': 0, 'recovered': 0, 'failures': [], 'invalid_inputs': [], 'source_unchanged': True}
    invalid = []
    for path in sorted((source.root/'receipts').glob('*.json')):
        receipt = json.loads(path.read_text(encoding='utf-8'))
        if not receipt.get('retrieval_validation_error'):
            continue
        try:
            source.read(receipt['kind'], receipt['identifier'])
        except SourceValidationError:
            invalid.append(receipt)
    with store.collection_lock():
        history = output/'retry-original-receipts'
        history.mkdir()
        for receipt in invalid:
            kind, identifier = receipt['kind'], receipt['identifier']
            result['attempted'] += 1
            result['invalid_inputs'].append({'kind':kind, 'identifier':identifier, 'old_sha256':receipt['sha256']})
            _atomic(history/(receipt['sha256']+'-'+hashlib.sha256(receipt['url'].encode()).hexdigest()+'.json'),
                    json.dumps(receipt, ensure_ascii=False, indent=2).encode())
            if progress:
                progress(f'Retrying invalid {kind} {identifier}')
            try:
                store.fetch(kind, identifier, retry_invalid=True)
                result['recovered'] += 1
            except Exception as error:
                result['failures'].append({'kind':kind, 'identifier':identifier, 'error':str(error)})
            _atomic(output/'retry-summary.json', json.dumps(result, indent=2).encode())
    return result
