from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import logging
import re
import sqlite3
import sys
from collections.abc import Iterator
from datetime import UTC
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit

import httpx
import pymupdf

from common.models import RawEvent

LOGGER = logging.getLogger(__name__)
DOCUMENT_HOSTS = {
    "www.federalregister.gov", "federalregister.gov", "public-inspection.federalregister.gov",
    "www.govinfo.gov", "govinfo.gov", "www.whitehouse.gov", "whitehouse.gov",
    "www.oge.gov", "www2.oge.gov", "oge.gov", "extapps2.oge.gov", "oge.box.com",
}
TICKER_FIELD = re.compile(r"\b(?i:ticker|trading symbol)\s*[:=]\s*([A-Z][A-Z0-9.-]{0,9})\b")
TRANSACTION = re.compile(r"\b(?:purchase|sale|exchange)\b", re.IGNORECASE)
PAREN_SYMBOL = re.compile(r"\(([A-Z][A-Z0-9.-]{0,9})\)")
AUDIO_TYPES = {"mp3", "wav", "mp4", "aac", "m4a", "ogg", "webm", "opus", "flac"}
CLAUSE_START = re.compile(
    r"^\s*(?:#{1,5}\s*)?(?:Sec(?:tion)?\.?(?:\s+\d+)|Annex\s+[IVXLCDM]+|\([a-z0-9]+\)\s+)", re.IGNORECASE
)


def pdf_markdown(data: bytes) -> str:
    chunks = []
    with pymupdf.open(stream=data, filetype="pdf") as document:
        if document.is_encrypted or len(document) > 320:
            raise ValueError("PDF is encrypted or exceeds the page cap")
        for number, page in enumerate(document, 1):
            text = page.get_text("text", sort=True).strip()
            tables = page.find_tables()
            sections = [f"## Page {number}", text]
            for table in tables.tables:
                cells = table.extract()
                if len(cells) < 2:
                    continue
                matrix = [[str(cell or "").replace("|", r"\|").replace("\n", " ") for cell in row]
                          for row in cells]
                if not matrix[0]:
                    continue
                rows = [matrix[0], ["---"] * len(matrix[0]), *matrix[1:]]
                sections.append("\n".join("| " + " | ".join(row) + " |" for row in rows))
            chunks.append("\n\n".join(section for section in sections if section))
    return "\n\n".join(chunks)


def clauses(text: str) -> list[str]:
    result = []
    current: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if current and (CLAUSE_START.search(line) or line.startswith("## Page ")):
            result.append(" ".join(" ".join(current).split()))
            current.clear()
        current.append(line.strip())
    if current:
        result.append(" ".join(" ".join(current).split()))
    if len(result) < 2:
        return [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]
    return result


def clause_diff(before: str, after: str) -> str:
    return "\n".join(difflib.unified_diff(clauses(before), clauses(after), fromfile="previous", tofile="current",
                                          n=1, lineterm=""))


def disclosed_tickers(text: str) -> list[dict]:
    selected: dict[str, str] = {}
    for line in text.splitlines():
        candidates = TICKER_FIELD.findall(line)
        if line.startswith("|") and TRANSACTION.search(line):
            candidates.extend(PAREN_SYMBOL.findall(line))
        for ticker in candidates:
            if ticker not in {"USD", "USA", "US", "N.A."}:
                selected.setdefault(ticker, line.strip()[:600])
    return [{"ticker": ticker, "description": line} for ticker, line in selected.items()]


class Parser:
    def __init__(self, path: Path, client: httpx.AsyncClient, *, attachment_hosts: set[str] | None = None,
                 whisper_model: str = "tiny.en", whisper_dir: Path = Path("models/whisper")) -> None:
        self.path = path
        self.client = client
        self.hosts = DOCUMENT_HOSTS | (attachment_hosts or set())
        self.whisper_model = whisper_model
        self.whisper_dir = whisper_dir
        self.audio_slot = asyncio.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.database() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS revisions (
                    event_id TEXT PRIMARY KEY, document_key TEXT NOT NULL, order_number TEXT,
                    observed TEXT NOT NULL, contents TEXT NOT NULL, diff TEXT NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS document_versions ON revisions(document_key, observed)")
            existing = {row[1] for row in db.execute("PRAGMA table_info(revisions)")}
            for column in ("stage", "received", "prior_id", "prior_stage"):
                if column not in existing:
                    db.execute(f"ALTER TABLE revisions ADD COLUMN {column} TEXT")
            db.execute("""
                UPDATE revisions SET stage=CASE
                    WHEN instr(event_id, ':public_inspection')>0 THEN 'public_inspection'
                    WHEN instr(event_id, ':published')>0 THEN 'published'
                    ELSE '' END, received=observed WHERE stage IS NULL
            """)

    @contextlib.contextmanager
    def database(self) -> Iterator[sqlite3.Connection]:
        with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            yield db

    async def parse(self, event: RawEvent) -> RawEvent:
        metadata = event.metadata.copy()
        text = event.text
        if metadata.get("local_only"):
            return event
        pdf = metadata.get("pdf_url")
        if isinstance(pdf, str):
            try:
                raw = await self.fetch(pdf, 35_000_000)
                markdown = await asyncio.to_thread(pdf_markdown, raw)
                if not any(line.strip() and not line.startswith("## Page ") for line in markdown.splitlines()):
                    raise ValueError("PDF has no embedded text")
                metadata["pdf_parsed"] = True
                # Prefer canonical official text when provided. Preserve parsed tables in the revision archive.
                if not metadata.get("has_full_text") or not text:
                    text = markdown
                else:
                    tables = "\n".join(line for line in markdown.splitlines() if line.startswith("| "))
                    if tables:
                        text += "\n\n## Extracted PDF tables\n\n" + tables
                if metadata.get("graph_only"):
                    metadata["verified_holdings"] = disclosed_tickers(markdown)
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                metadata["pdf_parse_error"] = type(exc).__name__
                if not text.strip() or metadata.get("graph_only"):
                    raise
        audio = metadata.get("media_url")
        if (isinstance(audio, str) and event.priority == "P0" and metadata.get("official_briefing")
                and event.topic == "raw.media"):
            try:
                transcript = await self.transcribe(audio, str(metadata.get("media_mime") or ""))
            except (httpx.HTTPError, OSError, RuntimeError, TimeoutError, TypeError, ValueError) as exc:
                metadata["transcription_error"] = type(exc).__name__
                if not text.strip():
                    raise
            else:
                metadata["transcribed"] = True
                text = "\n\n".join(part for part in [text, transcript] if part)
        if metadata.get("document_key") and text.strip():
            diff, prior_id, prior_stage = await asyncio.to_thread(self.record, event, metadata, text)
            metadata.update(clause_diff=diff, document_prior_id=prior_id, document_prior_stage=prior_stage)
        return event.model_copy(update={"text": text, "metadata": metadata})

    def record(self, event: RawEvent, metadata: dict, text: str) -> tuple[str, str | None, str | None]:
        key = str(metadata["document_key"])
        when = event.published_at.astimezone(UTC).isoformat()
        received = event.received_at.astimezone(UTC).isoformat()
        stage = str(metadata.get("document_stage") or "")
        with self.database() as db:
            existing = db.execute("SELECT diff,prior_id,prior_stage FROM revisions WHERE event_id=?", (event.id,)).fetchone()
            if existing:
                return existing
            revision_of = metadata.get("revision_of")
            prior = db.execute("""
                SELECT event_id,stage,contents FROM revisions
                WHERE document_key=? AND received<=? AND (
                    (event_id=? AND stage=?) OR
                    ((stage=? OR (stage='' AND ?!='public_inspection')) AND observed<?) OR
                    (?='published' AND stage='public_inspection')
                )
                ORDER BY CASE WHEN event_id=? THEN 0 WHEN stage=? THEN 1 ELSE 2 END,
                         observed DESC, received DESC, event_id DESC LIMIT 1
            """, (key, received, revision_of, stage, stage, stage, when, stage, revision_of, stage)).fetchone()
            corrections = [str(value) for value in metadata.get("correction_document_keys", [])][:20]
            if not prior and corrections:
                marks = ",".join("?" for _ in corrections)
                prior = db.execute(f"""
                    SELECT event_id,stage,contents FROM revisions
                    WHERE document_key IN ({marks}) AND stage='published' AND received<=?
                    ORDER BY observed DESC,received DESC,event_id DESC LIMIT 1
                """, (*corrections, received)).fetchone()
            references = [str(number) for number in metadata.get("executive_order_references", [])][:20]
            if not prior and references:
                marks = ",".join("?" for _ in references)
                prior = db.execute(f"""SELECT event_id,stage,contents FROM revisions
                    WHERE order_number IN ({marks}) AND observed<? AND received<=? AND stage!='public_inspection'
                    ORDER BY observed DESC,received DESC,event_id DESC LIMIT 1""", (*references, when, received)).fetchone()
            prior_id, prior_stage, contents = prior if prior else (None, None, "")
            diff = clause_diff(contents, text) if prior else ""
            db.execute("""INSERT INTO revisions
                (event_id,document_key,order_number,observed,contents,diff,stage,received,prior_id,prior_stage)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (
                event.id, key, str(metadata.get("executive_order_number") or ""), when, text, diff, stage, received,
                prior_id, prior_stage,
            ))
            return diff, prior_id, prior_stage

    async def fetch(self, url: str, limit: int) -> bytes:
        for _ in range(4):
            address = urlsplit(url)
            if (address.scheme != "https" or address.hostname not in self.hosts
                    or address.username or address.password or address.port not in {None, 443}):
                raise ValueError("Attachment host is outside the source allowlist")
            async with self.client.stream("GET", url, follow_redirects=False, timeout=40) as response:
                if response.is_redirect:
                    location = response.headers.get("Location")
                    if not location:
                        raise ValueError("Attachment redirect has no target")
                    url = urljoin(url, location)
                    continue
                response.raise_for_status()
                size = response.headers.get("Content-Length", "")
                if size.isdecimal() and int(size) > limit:
                    raise ValueError("Attachment exceeds the size cap")
                data = bytearray()
                async for block in response.aiter_bytes():
                    data.extend(block)
                    if len(data) > limit:
                        raise ValueError("Attachment exceeds the size cap")
                return bytes(data)
        raise ValueError("Attachment redirects exceeded the allowed number")

    async def transcribe(self, url: str, mime: str) -> str:
        suffix = Path(urlsplit(url).path).suffix.lower().lstrip(".")
        if suffix not in AUDIO_TYPES and not mime.startswith(("audio/", "video/")):
            raise ValueError("Unsupported audio or video attachment")
        async with self.audio_slot:
            data = await self.fetch(url, 100_000_000)
            with TemporaryDirectory(prefix="alpha-speech-") as directory:
                path = Path(directory) / f"recording.{suffix if suffix in AUDIO_TYPES else 'media'}"
                path.write_bytes(data)
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "parsers.whisper_worker", str(path),
                    "--model", self.whisper_model, "--cache", str(self.whisper_dir),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    output, _ = await asyncio.wait_for(process.communicate(), timeout=720)
                except (TimeoutError, asyncio.CancelledError):
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
                    raise
                if process.returncode:
                    raise RuntimeError(f"Whisper worker exit {process.returncode}")
                transcript = json.loads(output)
                if not isinstance(transcript, str):
                    raise TypeError("Whisper output was not text")
                return transcript
