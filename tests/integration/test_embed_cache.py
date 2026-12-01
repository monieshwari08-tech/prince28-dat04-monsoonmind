import uuid

from sqlalchemy import delete, select

from monsoonmind.db.chunks import ChunkRepository
from monsoonmind.db.models import Document, EmbeddingCache
from monsoonmind.db.session import make_engine, make_sessionmaker
from monsoonmind.ingest.chunk import Piece
from monsoonmind.ingest.embed import FakeEmbedder, cache_counts, embed_chunks


def make_factory(database_url):
    from monsoonmind.config import Settings

    engine = make_engine(Settings(app_env="ci", database_url=database_url, _env_file=None))
    return engine, make_sessionmaker(engine)


async def make_chunks(factory, token, strategy):
    async with factory() as session, session.begin():
        document = Document(
            external_id=f"embed-test-{token}",
            title="Embedding Cache Test",
            source_url="https://example.com/embed.pdf",
            licence="Public test data",
            doc_type="report",
            sha256=uuid.uuid4().hex + "a" * 32,
            metadata_={"source": "test"},
        )
        session.add(document)
        await session.flush()

        await ChunkRepository(session).save_chunks(
            document,
            strategy,
            [
                Piece(
                    ordinal=0,
                    kind="text",
                    text=f"Northeast monsoon rainfall statistics {token}",
                    page_no=1,
                    page_end=1,
                ),
                Piece(
                    ordinal=1,
                    kind="text",
                    text=f"Tamil Nadu district rainfall observations {token}",
                    page_no=2,
                    page_end=2,
                ),
            ],
        )
        return document.id


async def cleanup(factory, document_id, models):
    async with factory() as session, session.begin():
        await session.execute(delete(EmbeddingCache).where(EmbeddingCache.model.in_(models)))
        document = await session.get(Document, document_id)
        if document is not None:
            await session.delete(document)


async def test_embed_chunks_caches_vectors(database_url):
    engine, factory = make_factory(database_url)
    token = uuid.uuid4().hex
    strategy = f"s-{token[:12]}"
    model = f"fake-{token}"
    document_id = await make_chunks(factory, token, strategy)
    try:
        embedder = FakeEmbedder(model=model, dims=8)

        async with factory() as session:
            result = await embed_chunks(session, embedder, strategy, batch=2)

        assert result["embedded"] == 2
        assert result["batches"] == 1
        assert embedder.calls == 1

        async with factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(EmbeddingCache).where(EmbeddingCache.model == model)
                    )
                ).all()
            )

        assert len(rows) == 2
        assert all(len(row.vector) == 8 for row in rows)
    finally:
        await cleanup(factory, document_id, [model])
        await engine.dispose()


async def test_second_run_reuses_cached_vectors(database_url):
    engine, factory = make_factory(database_url)
    token = uuid.uuid4().hex
    strategy = f"s-{token[:12]}"
    model = f"fake-{token}"
    document_id = await make_chunks(factory, token, strategy)
    try:
        embedder = FakeEmbedder(model=model, dims=8)

        async with factory() as session:
            first = await embed_chunks(session, embedder, strategy)

        async with factory() as session:
            second = await embed_chunks(session, embedder, strategy)

        assert first["embedded"] == 2
        assert second["embedded"] == 0
        assert second["batches"] == 0
        assert embedder.calls == 1
    finally:
        await cleanup(factory, document_id, [model])
        await engine.dispose()


async def test_cache_is_separate_for_model_and_dimensions(database_url):
    engine, factory = make_factory(database_url)
    token = uuid.uuid4().hex
    strategy = f"s-{token[:12]}"
    model_a = f"model-a-{token}"
    model_b = f"model-b-{token}"
    document_id = await make_chunks(factory, token, strategy)
    try:
        first_embedder = FakeEmbedder(model=model_a, dims=8)
        second_embedder = FakeEmbedder(model=model_b, dims=4)

        async with factory() as session:
            await embed_chunks(session, first_embedder, strategy)

        async with factory() as session:
            counts = await cache_counts(session, second_embedder, strategy)

        assert counts == {"texts": 2, "cached": 0, "missing": 2}

        async with factory() as session:
            await embed_chunks(session, second_embedder, strategy)

        async with factory() as session:
            rows = list(
                (
                    await session.scalars(
                        select(EmbeddingCache).where(EmbeddingCache.model.in_([model_a, model_b]))
                    )
                ).all()
            )

        assert len(rows) == 4
        assert {row.model for row in rows} == {model_a, model_b}
    finally:
        await cleanup(factory, document_id, [model_a, model_b])
        await engine.dispose()
