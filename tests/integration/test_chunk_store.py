import uuid

from sqlalchemy import delete, func, select

from monsoonmind.db.chunks import ChunkRepository
from monsoonmind.db.models import Chunk, Document, Page
from monsoonmind.db.session import make_engine, make_sessionmaker
from monsoonmind.ingest.chunk import Piece


async def make_document(factory):
    async with factory() as session, session.begin():
        document = Document(
            external_id=f"chunk-test-{uuid.uuid4().hex}",
            title="Northeast Monsoon Report",
            source_url="https://example.com/monsoon.pdf",
            licence="Public test data",
            doc_type="report",
            sha256="a" * 64,
            metadata_={"source": "imd_chennai", "year": 2023},
        )
        session.add(document)
        await session.flush()

        session.add_all(
            [
                Page(
                    document_id=document.id,
                    page_no=1,
                    text="Northeast monsoon rainfall statistics for Tamil Nadu.",
                    headings=["NORTHEAST MONSOON"],
                ),
                Page(
                    document_id=document.id,
                    page_no=2,
                    text="District rainfall observations and measurements.",
                    headings=["RAINFALL"],
                ),
            ]
        )
        return document.id


def sample_pieces():
    return [
        Piece(
            ordinal=0,
            kind="parent",
            text="Northeast monsoon rainfall report",
            page_no=1,
            page_end=2,
            headings=["NORTHEAST MONSOON"],
        ),
        Piece(
            ordinal=1,
            kind="text",
            text="Tamil Nadu rainfall statistics",
            page_no=1,
            page_end=1,
            headings=["NORTHEAST MONSOON"],
            parent=0,
        ),
        Piece(
            ordinal=2,
            kind="text",
            text="District rainfall observations",
            page_no=2,
            page_end=2,
            headings=["RAINFALL"],
            parent=0,
        ),
    ]


async def test_chunks_store_page_parent_and_metadata(database_url):
    engine = make_engine_from_url(database_url)
    factory = make_sessionmaker(engine)

    try:
        document_id = await make_document(factory)

        async with factory() as session, session.begin():
            document = await session.get(Document, document_id)
            repository = ChunkRepository(session)
            count = await repository.save_chunks(document, "structure", sample_pieces())
            assert count == 3

        async with factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(Chunk)
                        .where(Chunk.document_id == document_id)
                        .order_by(Chunk.ordinal)
                    )
                ).all()
            )

        assert len(rows) == 3
        assert rows[0].parent_id is None
        assert rows[1].parent_id == rows[0].id
        assert rows[2].parent_id == rows[0].id
        assert rows[1].page_no == 1
        assert rows[2].page_no == 2
        assert rows[1].headings == ["NORTHEAST MONSOON"]
        assert rows[1].metadata_["year"] == 2023
    finally:
        await engine.dispose()


async def test_chunk_save_is_idempotent_and_rebuild_replaces(database_url):
    engine = make_engine_from_url(database_url)
    factory = make_sessionmaker(engine)

    try:
        document_id = await make_document(factory)

        async with factory() as session, session.begin():
            document = await session.get(Document, document_id)
            repository = ChunkRepository(session)
            first = await repository.save_chunks(document, "structure", sample_pieces())
            second = await repository.save_chunks(document, "structure", sample_pieces())

        assert first == 3
        assert second == 0

        replacement = [
            Piece(
                ordinal=0,
                kind="text",
                text="Rebuilt rainfall summary",
                page_no=1,
                page_end=1,
            )
        ]

        async with factory() as session, session.begin():
            document = await session.get(Document, document_id)
            repository = ChunkRepository(session)
            rebuilt = await repository.save_chunks(document, "structure", replacement, rebuild=True)

        async with factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(Chunk).where(
                            Chunk.document_id == document_id,
                            Chunk.strategy == "structure",
                        )
                    )
                ).all()
            )

        assert rebuilt == 1
        assert len(rows) == 1
        assert rows[0].text == "Rebuilt rainfall summary"
    finally:
        await engine.dispose()


async def test_chunk_jsonb_metadata_filter(database_url):
    engine = make_engine_from_url(database_url)
    factory = make_sessionmaker(engine)

    try:
        document_id = await make_document(factory)

        async with factory() as session, session.begin():
            document = await session.get(Document, document_id)
            await ChunkRepository(session).save_chunks(document, "structure", sample_pieces())

        async with factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(Chunk).where(
                            Chunk.document_id == document_id,
                            Chunk.metadata_.contains({"year": 2023}),
                        )
                    )
                ).all()
            )

        assert len(rows) == 3
        assert all(row.metadata_["source"] == "imd_chennai" for row in rows)
    finally:
        await engine.dispose()


async def test_chunk_stats_and_document_cascade_delete(database_url):
    engine = make_engine_from_url(database_url)
    factory = make_sessionmaker(engine)

    try:
        document_id = await make_document(factory)

        async with factory() as session, session.begin():
            document = await session.get(Document, document_id)
            await ChunkRepository(session).save_chunks(document, "structure", sample_pieces())
            await ChunkRepository(session).save_chunks(document, "fixed", sample_pieces())

        async with factory() as session:
            total = await session.scalar(
                select(func.count(Chunk.id)).where(Chunk.document_id == document_id)
            )
            structure_count = await ChunkRepository(session).existing_count(
                document_id, "structure"
            )
            fixed_count = await ChunkRepository(session).existing_count(document_id, "fixed")

        assert total == 6
        assert structure_count == 3
        assert fixed_count == 3

        async with factory() as session, session.begin():
            await session.execute(delete(Document).where(Document.id == document_id))

        async with factory() as session:
            remaining_chunks = await session.scalar(
                select(func.count(Chunk.id)).where(Chunk.document_id == document_id)
            )
            remaining_pages = await session.scalar(
                select(func.count(Page.id)).where(Page.document_id == document_id)
            )

        assert remaining_chunks == 0
        assert remaining_pages == 0
    finally:
        await engine.dispose()


def make_engine_from_url(database_url):
    from monsoonmind.config import Settings

    return make_engine(
        Settings(
            app_env="ci",
            database_url=database_url,
            _env_file=None,
        )
    )
