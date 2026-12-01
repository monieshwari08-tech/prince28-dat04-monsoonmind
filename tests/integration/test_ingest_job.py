import uuid

import pytest
from arq import Retry
from sqlalchemy import select

from monsoonmind.config import Settings
from monsoonmind.db.ingest_jobs import IngestJobRepository
from monsoonmind.db.models import Chunk, Document, EmbeddingCache, IngestItem
from monsoonmind.db.session import make_engine, make_sessionmaker
from monsoonmind.ingest import worker
from monsoonmind.ingest.embed import FakeEmbedder

PAGES = [
    {
        "page_no": 1,
        "text": (
            "# Northeast Monsoon\n\n"
            "Tamil Nadu rainfall report with district observations, "
            "seasonal rainfall measurements and monsoon statistics."
        ),
        "headings": ["Northeast Monsoon"],
    }
]


async def create_item(factory, record):
    async with factory() as session, session.begin():
        ids = await IngestJobRepository(session).create([record], job_id=uuid.uuid4().hex)
        return ids[0]


async def get_item(factory, item_id):
    async with factory() as session:
        item = await session.get(IngestItem, item_id)
        return item.status, item.attempts, item.error


def configure_worker(monkeypatch, database_url, max_tries=3):
    settings = Settings(
        app_env="ci",
        database_url=database_url,
        ingest_max_tries=max_tries,
        chunk_strategy="structure",
        chunk_tokens=400,
        chunk_overlap=60,
        _env_file=None,
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)


def make_record(tmp_path, name="report.txt"):
    path = tmp_path / name
    path.write_text(
        "Northeast monsoon rainfall report. " * 8,
        encoding="utf-8",
    )
    return {
        "url": f"https://example.com/{name}",
        "path": str(path),
        "title": "Northeast Monsoon Report",
        "licence": "Public test data",
        "sha256": "a" * 64,
        "source": "imd_chennai",
    }


async def test_ingest_item_is_idempotent(database_url, monkeypatch, tmp_path):
    configure_worker(monkeypatch, database_url)
    monkeypatch.setattr(worker, "parse_pages", lambda path: PAGES)

    async def no_metadata(*args, **kwargs):
        return None

    monkeypatch.setattr(worker, "_extract_document_metadata", no_metadata)

    engine = make_engine(Settings(app_env="ci", database_url=database_url, _env_file=None))
    factory = make_sessionmaker(engine)

    try:
        record = make_record(tmp_path)
        item_id = await create_item(factory, record)

        embedder = FakeEmbedder(model=f"test-{uuid.uuid4().hex[:12]}", dims=64)
        ctx = {"embedder": embedder}
        first = await worker.process_ingest_item(ctx, item_id)
        second = await worker.process_ingest_item(ctx, item_id)
        calls_after_first = embedder.calls

        repeated_item_id = await create_item(factory, record)
        repeated = await worker.process_ingest_item(ctx, repeated_item_id)

        assert first["status"] == "done"
        assert second["status"] == "done"
        assert repeated["status"] == "done"
        assert embedder.calls == calls_after_first

        async with factory() as session:
            documents = list(
                (
                    await session.scalars(
                        select(Document).where(Document.source_url == record["url"])
                    )
                ).all()
            )
            chunks = list(
                (
                    await session.scalars(select(Chunk).where(Chunk.document_id == documents[0].id))
                ).all()
            )
            vectors = list(
                (
                    await session.scalars(
                        select(EmbeddingCache).where(EmbeddingCache.model == embedder.model)
                    )
                ).all()
            )

        assert len(documents) == 1
        assert len(chunks) > 0
        assert len(vectors) == len({chunk.sha256 for chunk in chunks if chunk.kind != "parent"})
        assert embedder.calls > 0
        assert (await get_item(factory, item_id))[1] == 1
    finally:
        await engine.dispose()


async def test_permanent_invalid_item_is_failed(database_url, monkeypatch, tmp_path):
    configure_worker(monkeypatch, database_url, max_tries=1)

    engine = make_engine(Settings(app_env="ci", database_url=database_url, _env_file=None))
    factory = make_sessionmaker(engine)

    try:
        record = {
            "path": str(tmp_path / "missing.txt"),
            "title": "Invalid source",
        }
        item_id = await create_item(factory, record)

        with pytest.raises(ValueError):
            await worker.process_ingest_item({}, item_id)

        status, attempts, error = await get_item(factory, item_id)
        assert status == "failed"
        assert attempts == 1
        assert error

        async with factory() as session:
            dead_letters = await IngestJobRepository(session).list_dead_letters()
        assert any(row["item_id"] == item_id for row in dead_letters)
    finally:
        await engine.dispose()


async def test_transient_failure_can_be_retried_and_recovered(database_url, monkeypatch, tmp_path):
    configure_worker(monkeypatch, database_url, max_tries=2)

    engine = make_engine(Settings(app_env="ci", database_url=database_url, _env_file=None))
    factory = make_sessionmaker(engine)

    try:
        item_id = await create_item(factory, make_record(tmp_path))

        def fail_parse(path):
            raise RuntimeError("temporary parser failure")

        monkeypatch.setattr(worker, "parse_pages", fail_parse)

        with pytest.raises(Retry) as retry_info:
            await worker.process_ingest_item({}, item_id)

        assert retry_info.value.defer_score == 30000
        assert (await get_item(factory, item_id))[0:2] == ("queued", 1)

        with pytest.raises(RuntimeError):
            await worker.process_ingest_item({}, item_id)

        assert (await get_item(factory, item_id))[0:2] == ("failed", 2)

        async with factory() as session, session.begin():
            job_id = (await session.get(IngestItem, item_id)).job_id
            await IngestJobRepository(session).retry_failed(job_id)

        monkeypatch.setattr(worker, "parse_pages", lambda path: PAGES)

        async def no_metadata(*args, **kwargs):
            return None

        monkeypatch.setattr(worker, "_extract_document_metadata", no_metadata)

        result = await worker.process_ingest_item({}, item_id)

        assert result["status"] == "done"
        assert (await get_item(factory, item_id))[0:2] == ("done", 1)
    finally:
        await engine.dispose()


async def test_chunks_are_saved_when_extraction_fails_then_metadata_refreshes(
    database_url, monkeypatch, tmp_path
):
    configure_worker(monkeypatch, database_url)
    monkeypatch.setattr(worker, "parse_pages", lambda path: PAGES)

    engine = make_engine(Settings(app_env="ci", database_url=database_url, _env_file=None))
    factory = make_sessionmaker(engine)

    try:
        record = make_record(tmp_path)
        first_id = await create_item(factory, record)
        second_id = await create_item(factory, record)

        extraction_results = [
            None,
            {
                "doc_kind": "report",
                "year": 2023,
                "language": "en",
                "summary": "Northeast monsoon rainfall report for Tamil Nadu.",
                "topics": ["rainfall", "monsoon"],
            },
        ]

        async def fake_extract(*args, **kwargs):
            return extraction_results.pop(0)

        monkeypatch.setattr(worker, "_extract_document_metadata", fake_extract)

        first = await worker.process_ingest_item({}, first_id)
        assert first["status"] == "done"

        async with factory() as session:
            before = list((await session.scalars(select(Chunk))).all())

        assert before
        assert not before[0].metadata_.get("extracted")

        second = await worker.process_ingest_item({}, second_id)
        assert second["status"] == "done"

        async with factory() as session:
            after = list((await session.scalars(select(Chunk))).all())

        assert len(after) == len(before)
        assert after[0].metadata_["extracted"]["year"] == 2023
    finally:
        await engine.dispose()


async def test_worker_stops_after_maximum_attempts(database_url, monkeypatch, tmp_path):
    configure_worker(monkeypatch, database_url, max_tries=2)

    engine = make_engine(Settings(app_env="ci", database_url=database_url, _env_file=None))
    factory = make_sessionmaker(engine)

    try:
        item_id = await create_item(factory, make_record(tmp_path))

        def crash_worker(path):
            raise RuntimeError("simulated worker crash")

        monkeypatch.setattr(worker, "parse_pages", crash_worker)

        with pytest.raises(Retry):
            await worker.process_ingest_item({}, item_id)

        with pytest.raises(RuntimeError):
            await worker.process_ingest_item({}, item_id)

        status, attempts, error = await get_item(factory, item_id)
        assert status == "failed"
        assert attempts == 2
        assert "worker crash" in error

        async with factory() as session:
            dead_letters = await IngestJobRepository(session).list_dead_letters()
        assert any(row["item_id"] == item_id for row in dead_letters)
    finally:
        await engine.dispose()
