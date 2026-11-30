"""Persist parsed documents, pages, and parse failures in Postgres."""

import hashlib
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from monsoonmind.db.models import Document, Page, ParseFailure


def make_external_id(url: str) -> str:
    """Create a stable document ID from its source URL."""
    return "imd-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]


async def record_failure(
    session: AsyncSession,
    row: dict,
    reason: str,
    detail: str,
) -> None:
    """Create or update a parse failure record."""
    path = row.get("path", "")
    failure = await session.scalar(select(ParseFailure).where(ParseFailure.path == path))

    if failure is None:
        session.add(
            ParseFailure(
                path=path,
                sha256=row.get("sha256", ""),
                source_url=row.get("url"),
                reason=reason,
                detail=detail[:4000],
                attempts=1,
            )
        )
    else:
        failure.sha256 = row.get("sha256", "")
        failure.source_url = row.get("url")
        failure.reason = reason
        failure.detail = detail[:4000]
        failure.attempts = (failure.attempts or 0) + 1


async def store_parsed_document(
    session: AsyncSession,
    row: dict,
    path: Path,
    pages: list[dict],
) -> str:
    """Insert or update a document and its parsed pages.

    The caller must provide an active transaction.
    Returns: inserted, updated, or skipped.
    """
    url = row["url"]
    doc_id = make_external_id(url)

    document = await session.scalar(select(Document).where(Document.external_id == doc_id))

    if document is not None and document.sha256 == row.get("sha256"):
        existing_page = await session.scalar(
            select(Page.id).where(Page.document_id == document.id).limit(1)
        )
        if existing_page is not None:
            await session.execute(delete(ParseFailure).where(ParseFailure.path == str(path)))
            return "skipped"

    metadata = {
        "source": row.get("source"),
        "path": str(path),
        "content_type": row.get("content_type"),
        "bytes": row.get("bytes"),
        "via": row.get("via"),
    }

    if document is None:
        document = Document(
            external_id=doc_id,
            title=row.get("title") or path.name,
            source_url=url,
            licence=row.get("licence"),
            doc_type="report",
            published_on=None,
            sha256=row.get("sha256") or "",
            metadata_=metadata,
        )
        session.add(document)
        await session.flush()
        result = "inserted"
    else:
        document.title = row.get("title") or path.name
        document.source_url = url
        document.licence = row.get("licence")
        document.doc_type = "report"
        document.sha256 = row.get("sha256") or ""
        document.metadata_ = metadata

        await session.execute(delete(Page).where(Page.document_id == document.id))
        result = "updated"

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

    return result
