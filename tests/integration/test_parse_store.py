from sqlalchemy import func, select

from monsoonmind.config import Settings
from monsoonmind.db.models import Document, Page, ParseFailure
from monsoonmind.db.session import make_engine, make_sessionmaker
from monsoonmind.ingest.store import record_failure, store_parsed_document


def make_row(path, sha256="a" * 64):
    return {
        "url": f"https://example.com/{path.parent.name}/monsoon-report.pdf",
        "path": str(path),
        "sha256": sha256,
        "title": "Monsoon Report",
        "source": "imd_chennai",
        "content_type": "application/pdf",
        "bytes": 1024,
        "via": "test",
        "licence": "Public IMD publication",
    }


PAGES = [
    {
        "page_no": 1,
        "text": "Northeast monsoon rainfall report for Tamil Nadu.",
        "headings": ["NORTHEAST MONSOON"],
    },
    {
        "page_no": 2,
        "text": "District rainfall statistics and observations.",
        "headings": ["RAINFALL STATISTICS"],
    },
]


async def test_store_inserts_document_and_pages(database_url, tmp_path):
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    factory = make_sessionmaker(engine)
    path = tmp_path / "report.pdf"
    row = make_row(path)

    try:
        async with factory() as session, session.begin():
            result = await store_parsed_document(session, row, path, PAGES)

        assert result == "inserted"

        async with factory() as session:
            document = await session.scalar(
                select(Document).where(Document.source_url == row["url"])
            )
            pages = list(
                await session.scalars(
                    select(Page).where(Page.document_id == document.id).order_by(Page.page_no)
                )
            )

        assert document.title == "Monsoon Report"
        assert document.sha256 == row["sha256"]
        assert len(pages) == 2
        assert pages[0].page_no == 1
        assert pages[0].headings == ["NORTHEAST MONSOON"]
        assert "District rainfall" in pages[1].text
    finally:
        await engine.dispose()


async def test_store_skips_unchanged_document(database_url, tmp_path):
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    factory = make_sessionmaker(engine)
    path = tmp_path / "report.pdf"
    row = make_row(path)

    try:
        async with factory() as session, session.begin():
            first = await store_parsed_document(session, row, path, PAGES)
        async with factory() as session, session.begin():
            second = await store_parsed_document(session, row, path, PAGES)

        assert first == "inserted"
        assert second == "skipped"

        async with factory() as session:
            document = await session.scalar(
                select(Document).where(Document.source_url == row["url"])
            )
            count = await session.scalar(
                select(func.count()).select_from(Page).where(Page.document_id == document.id)
            )
        assert count == 2
    finally:
        await engine.dispose()


async def test_store_updates_changed_document(database_url, tmp_path):
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    factory = make_sessionmaker(engine)
    path = tmp_path / "report.pdf"
    row = make_row(path)

    changed_pages = [
        {
            "page_no": 1,
            "text": "Updated monsoon rainfall report.",
            "headings": ["UPDATED REPORT"],
        }
    ]

    try:
        async with factory() as session, session.begin():
            await store_parsed_document(session, row, path, PAGES)

        changed_row = make_row(path, sha256="b" * 64)
        async with factory() as session, session.begin():
            result = await store_parsed_document(session, changed_row, path, changed_pages)

        assert result == "updated"

        async with factory() as session:
            document = await session.scalar(
                select(Document).where(Document.source_url == row["url"])
            )
            pages = list(await session.scalars(select(Page).where(Page.document_id == document.id)))

        assert document.sha256 == "b" * 64
        assert len(pages) == 1
        assert pages[0].text == "Updated monsoon rainfall report."
    finally:
        await engine.dispose()


async def test_record_failure_creates_and_increments_attempts(database_url, tmp_path):
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    factory = make_sessionmaker(engine)
    row = make_row(tmp_path / "broken.pdf")

    try:
        async with factory() as session, session.begin():
            await record_failure(session, row, "corrupt", "First failure")

        async with factory() as session, session.begin():
            await record_failure(session, row, "corrupt", "Second failure")

        async with factory() as session:
            failure = await session.scalar(
                select(ParseFailure).where(ParseFailure.path == row["path"])
            )

        assert failure is not None
        assert failure.attempts == 2
        assert failure.detail == "Second failure"
    finally:
        await engine.dispose()
