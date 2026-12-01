"""ARQ worker for reliable document ingestion, extraction and chunking."""

import hashlib
import logging
from pathlib import Path

from arq import Retry
from arq.connections import RedisSettings
from sqlalchemy import delete, select, update

from monsoonmind.config import get_settings
from monsoonmind.db.chunks import ChunkRepository
from monsoonmind.db.ingest_jobs import IngestJobRepository
from monsoonmind.db.llm_calls import make_recorder
from monsoonmind.db.models import Chunk, Document, IngestItem, Page, ParseFailure
from monsoonmind.db.session import make_engine, make_sessionmaker
from monsoonmind.ingest.chunk import chunk_pages
from monsoonmind.ingest.embed import EmbeddingError, TokenPace, embed_chunks
from monsoonmind.ingest.fetch import RETRYABLE, Manifest, Source, fetch_all
from monsoonmind.ingest.parse import detect_suffix, parse_pages
from monsoonmind.llm.doc_meta import DocMeta
from monsoonmind.llm.extract import extract_metadata
from monsoonmind.llm.gateway import build_gateway

logger = logging.getLogger(__name__)


class PermanentIngestError(Exception):
    """An ingestion error that should not be retried."""


def external_id(url: str) -> str:
    """Create a stable document ID from its source URL."""
    return "imd-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


async def _extract_document_metadata(settings, session_factory, title, pages):
    """Try metadata extraction. Failure must not prevent chunk creation."""
    document_text = "\n\n".join(f"[Page {page['page_no']}]\n{page['text']}" for page in pages)

    try:
        gateway = build_gateway(settings, recorder=make_recorder(session_factory))
        result = await extract_metadata(
            gateway,
            document_text,
            schema=DocMeta,
            prompt_path=str(settings.prompts_dir / "extract_v1.md"),
            title=title,
        )

        if result.metadata is None:
            logger.warning(
                "Metadata extraction returned no valid result: %s",
                result.errors,
            )
            return None

        return result.metadata.model_dump(mode="json")

    except Exception:
        logger.exception("Metadata extraction failed; continuing with chunking")
        return None


async def process_ingest_item(ctx: dict, item_id: int) -> dict:
    """Process one document: fetch, parse, extract metadata and chunk."""
    settings = get_settings()
    engine = make_engine(settings)
    session_factory = make_sessionmaker(engine)

    try:
        # Claim the item and record the attempt.
        async with session_factory() as session, session.begin():
            item = await session.get(IngestItem, item_id)
            if item is None:
                return {"item_id": item_id, "status": "missing"}
            if item.status == "done":
                return {"item_id": item_id, "status": "done"}

            item.status = "running"
            item.attempts = (item.attempts or 0) + 1
            row = dict(item.record)

        try:
            path = Path(row.get("path", ""))
            logger.info("Item %s: checking file", item_id)

            if not path.is_file():
                if not row.get("url") or not row.get("licence"):
                    raise ValueError("Missing local file, URL, or licence")

                source = Source(
                    url=row["url"],
                    source=str(row.get("source") or "unknown"),
                    licence=row["licence"],
                    title=str(row.get("title") or ""),
                )
                await fetch_all(
                    [source],
                    root=Path.cwd(),
                    max_concurrency=1,
                    per_host_delay=60.0 / settings.ingest_rpm,
                    max_attempts=settings.ingest_max_tries,
                )

                manifest = Manifest(settings.manifest_file)
                downloaded = manifest.records.get(source.url, {})
                if downloaded.get("status") != "downloaded":
                    message = (
                        f"Download {downloaded.get('status', 'missing')}: "
                        f"{downloaded.get('error', 'no manifest result')}"
                    )
                    code = downloaded.get("http_status")
                    if downloaded.get("status") == "blocked" or (
                        code is not None and code not in RETRYABLE
                    ):
                        raise PermanentIngestError(message)
                    raise RuntimeError(message)

                row = downloaded
                path = Path(row["path"])

            if not path.is_file():
                raise FileNotFoundError(str(path))

            logger.info("Item %s: parsing %s", item_id, path)
            pages = parse_pages(path)
            total_chars = sum(len(page["text"]) for page in pages)
            logger.info(
                "Item %s: parsed %s pages, %s chars",
                item_id,
                len(pages),
                total_chars,
            )

            if total_chars < 50:
                reason = "no_text_layer" if detect_suffix(path) == ".pdf" else "empty"
                detail = f"Extracted only {total_chars} characters"

                async with session_factory() as session, session.begin():
                    failure = await session.scalar(
                        select(ParseFailure).where(ParseFailure.path == str(path))
                    )
                    if failure is None:
                        session.add(
                            ParseFailure(
                                path=str(path),
                                sha256=row.get("sha256", ""),
                                source_url=row.get("url"),
                                reason=reason,
                                detail=detail,
                                attempts=1,
                            )
                        )
                    else:
                        failure.reason = reason
                        failure.detail = detail
                        failure.attempts = (failure.attempts or 0) + 1

                    await IngestJobRepository(session).dead_letter(item_id, f"{reason}: {detail}")

                return {"item_id": item_id, "status": "failed", "reason": reason}

            url = row["url"]
            doc_id = external_id(url)
            digest = row.get("sha256") or hashlib.sha256(path.read_bytes()).hexdigest()

            # Save document and pages. Replace old chunks if content changed.
            async with session_factory() as session, session.begin():
                document = await session.scalar(
                    select(Document).where(Document.external_id == doc_id)
                )

                has_pages = False
                if document is not None:
                    has_pages = (
                        await session.scalar(
                            select(Page.id).where(Page.document_id == document.id).limit(1)
                        )
                    ) is not None

                is_new_content = document is None or document.sha256 != digest or not has_pages

                if document is None:
                    document = Document(
                        external_id=doc_id,
                        title=row.get("title") or path.name,
                        source_url=url,
                        licence=row.get("licence"),
                        doc_type="report",
                        sha256=digest,
                        metadata_={
                            "source": row.get("source"),
                            "path": str(path),
                            "content_type": row.get("content_type"),
                            "bytes": row.get("bytes"),
                            "via": row.get("via"),
                        },
                    )
                    session.add(document)
                    await session.flush()
                elif is_new_content:
                    document.title = row.get("title") or path.name
                    document.source_url = url
                    document.licence = row.get("licence")
                    document.doc_type = "report"
                    document.sha256 = digest
                    document.metadata_ = {
                        "source": row.get("source"),
                        "path": str(path),
                        "content_type": row.get("content_type"),
                        "bytes": row.get("bytes"),
                        "via": row.get("via"),
                    }
                    await session.execute(delete(Chunk).where(Chunk.document_id == document.id))
                    await session.execute(delete(Page).where(Page.document_id == document.id))

                if is_new_content:
                    session.add_all(
                        [
                            Page(
                                document_id=document.id,
                                page_no=page["page_no"],
                                text=page["text"],
                                headings=page["headings"],
                            )
                            for page in pages
                        ]
                    )

                await session.execute(delete(ParseFailure).where(ParseFailure.path == str(path)))
                document_id = document.id
                document_title = document.title
                existing_metadata = dict(document.metadata_ or {})

            # Extract only when metadata has not already been extracted.
            extracted = None
            if not existing_metadata.get("extracted"):
                extracted = await _extract_document_metadata(
                    settings,
                    session_factory,
                    document_title,
                    pages,
                )

            # Persist extracted metadata and chunks in one transaction.
            async with session_factory() as session, session.begin():
                document = await session.get(Document, document_id)
                metadata = dict(document.metadata_ or {})

                if extracted is not None:
                    metadata["extracted"] = extracted
                    document.metadata_ = metadata

                repository = ChunkRepository(session)
                stored_pages = await repository.get_pages(document_id)

                pieces = chunk_pages(
                    stored_pages,
                    strategy=settings.chunk_strategy,
                    max_tokens=settings.chunk_tokens,
                    overlap=settings.chunk_overlap,
                )

                inserted = await repository.save_chunks(
                    document,
                    settings.chunk_strategy,
                    pieces,
                )

                # Refresh existing chunk metadata after a successful extraction.
                if extracted is not None:
                    await session.execute(
                        update(Chunk)
                        .where(
                            Chunk.document_id == document_id,
                            Chunk.strategy == settings.chunk_strategy,
                        )
                        .values(metadata_=metadata)
                    )

                item = await session.get(IngestItem, item_id)
                item.pages = len(pages)

            embedder = ctx.get("embedder")
            if embedder is not None:
                async with session_factory() as session:
                    embedded = await embed_chunks(
                        session,
                        embedder,
                        settings.chunk_strategy,
                        batch=settings.embed_batch,
                        pace=TokenPace(settings.embed_tpm),
                        document_id=document_id,
                    )
                logger.info("Item %s embedded %s chunks", item_id, embedded["embedded"])

            async with session_factory() as session, session.begin():
                item = await session.get(IngestItem, item_id)
                item.status = "done"
                item.error = ""

            logger.info(
                "Item %s completed: %s pages, %s chunks",
                item_id,
                len(pages),
                inserted,
            )
            return {
                "item_id": item_id,
                "status": "done",
                "pages": len(pages),
                "chunks": inserted,
                "duplicate": not is_new_content,
            }

        except Exception as exc:
            attempts = 0
            permanent = isinstance(exc, (PermanentIngestError, ValueError)) or (
                isinstance(exc, EmbeddingError) and exc.status in {400, 401, 403, 404}
            )

            async with session_factory() as session, session.begin():
                item = await session.get(IngestItem, item_id)
                if item is not None:
                    attempts = item.attempts or 0
                    if permanent or attempts >= settings.ingest_max_tries:
                        await IngestJobRepository(session).dead_letter(item_id, str(exc))
                    else:
                        item.status = "queued"
                        item.error = str(exc)[:4000]

            if not permanent and attempts < settings.ingest_max_tries:
                raise Retry(defer=attempts * 30) from exc
            raise

    finally:
        await engine.dispose()


class WorkerSettings:
    """ARQ worker configuration."""

    functions = [process_ingest_item]
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = get_settings().ingest_concurrency
    job_timeout = get_settings().ingest_job_timeout
    max_tries = get_settings().ingest_max_tries
