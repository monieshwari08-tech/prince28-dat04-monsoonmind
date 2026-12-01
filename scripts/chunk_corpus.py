"""Generate and persist chunks for parsed documents."""

import argparse
import asyncio

from sqlalchemy import select

from monsoonmind.config import get_settings
from monsoonmind.db.chunks import ChunkRepository
from monsoonmind.db.models import Document
from monsoonmind.db.session import make_engine, make_sessionmaker
from monsoonmind.ingest.chunk import chunk_pages


def arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--strategy",
        choices=["structure", "fixed"],
        default="structure",
    )
    parser.add_argument("--tokens", type=int, default=400)
    parser.add_argument("--overlap", type=int, default=60)
    parser.add_argument("--rebuild", action="store_true")
    return parser.parse_args()


async def main():
    args = arguments()

    if args.tokens <= 0:
        raise SystemExit("--tokens must be positive")
    if args.overlap < 0 or args.overlap >= args.tokens:
        raise SystemExit("--overlap must be >= 0 and less than --tokens")

    settings = get_settings()
    engine = make_engine(settings)
    factory = make_sessionmaker(engine)

    documents = inserted = skipped = no_pages = 0

    try:
        async with factory() as session:
            result = await session.execute(select(Document).order_by(Document.id))
            document_ids = [doc.id for doc in result.scalars().all()]

        for document_id in document_ids:
            async with factory() as session, session.begin():
                document = await session.get(Document, document_id)
                if document is None:
                    continue

                repo = ChunkRepository(session)
                existing = await repo.existing_count(document.id, args.strategy)

                if existing and not args.rebuild:
                    skipped += 1
                    continue

                pages = await repo.get_pages(document.id)
                if not pages:
                    no_pages += 1
                    continue

                pieces = chunk_pages(
                    pages,
                    strategy=args.strategy,
                    max_tokens=args.tokens,
                    overlap=args.overlap,
                )

                count = await repo.save_chunks(
                    document,
                    args.strategy,
                    pieces,
                    rebuild=args.rebuild,
                )

                documents += 1
                inserted += count

        print(
            f"strategy={args.strategy} documents_chunked={documents} "
            f"chunks_inserted={inserted} skipped_existing={skipped} "
            f"documents_without_pages={no_pages}"
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
