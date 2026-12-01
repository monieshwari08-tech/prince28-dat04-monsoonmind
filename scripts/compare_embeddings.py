"""Compare cached embedding models using retrieval hit@5 and MRR."""

import argparse
import asyncio

from sqlalchemy import select

from monsoonmind.config import get_settings
from monsoonmind.db.models import Chunk, Document, EmbeddingCache
from monsoonmind.db.session import make_engine, make_sessionmaker
from monsoonmind.ingest.embed import build_embedder, cosine
from monsoonmind.retrieval.evalset import hit_at_k, load_evalset, reciprocal_rank


async def compare(models: list[str], show: bool) -> None:
    settings = get_settings()
    evalset = load_evalset()
    engine = make_engine(settings)
    sessions = make_sessionmaker(engine)

    try:
        async with sessions() as session:
            chunks = (
                await session.execute(
                    select(
                        Chunk.sha256,
                        Chunk.text,
                        Chunk.page_no,
                        Document.title,
                        Document.external_id,
                        Document.source_url,
                    )
                    .join(Document, Chunk.document_id == Document.id)
                    .where(
                        Chunk.strategy == settings.chunk_strategy,
                        Chunk.kind != "parent",
                    )
                )
            ).all()

            print(f"Evaluation questions: {len(evalset)}")
            print(f"Candidate chunks: {len(chunks)}")
            print()

            for spec in models:
                name, dims = spec, None
                if "@" in spec:
                    name, raw_dims = spec.rsplit("@", 1)
                    dims = int(raw_dims)

                embedder = build_embedder(settings, name, dims)
                if embedder is None:
                    print(f"{spec}: no API key configured; skipped")
                    continue

                cache_rows = (
                    await session.execute(
                        select(EmbeddingCache.sha256, EmbeddingCache.vector).where(
                            EmbeddingCache.model == embedder.model,
                            EmbeddingCache.dims == embedder.dims,
                        )
                    )
                ).all()
                cache = {sha: vector for sha, vector in cache_rows}

                available = [row for row in chunks if row.sha256 in cache]
                if not available:
                    print(
                        f"{spec}: no cached chunk vectors ({embedder.model}, {embedder.dims} dims)"
                    )
                    continue

                queries = [item["q"] for item in evalset]
                query_vectors = await embedder.embed(queries, query=True)

                ranked_lists = []
                for query_vector in query_vectors:
                    ranked = sorted(
                        available,
                        key=lambda row: cosine(query_vector, cache[row.sha256]),
                        reverse=True,
                    )
                    ranked_lists.append(
                        [
                            {
                                "doc": row.title,
                                "title": row.title,
                                "source_url": row.source_url,
                                "page": row.page_no,
                            }
                            for row in ranked[:5]
                        ]
                    )

                hits = [
                    hit_at_k(results, item["expect"], 5)
                    for item, results in zip(evalset, ranked_lists, strict=True)
                ]
                mrr = sum(
                    reciprocal_rank(results, item["expect"])
                    for item, results in zip(evalset, ranked_lists, strict=True)
                ) / len(evalset)

                print(
                    f"{spec:42} cached_chunks={len(available):4}/{len(chunks):4} "
                    f"hit@5={sum(hits) / len(hits):.3f} MRR={mrr:.3f}"
                )

                if show:
                    for item, results, hit in zip(evalset, ranked_lists, hits, strict=True):
                        print(f"  {'HIT' if hit else 'MISS'}: {item['q']}")
                        for result in results[:3]:
                            print(f"      {result['doc']} (page {result['page']})")

    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("models", nargs="+")
    parser.add_argument("--show", action="store_true")
    args = parser.parse_args()
    asyncio.run(compare(args.models, args.show))


if __name__ == "__main__":
    main()
