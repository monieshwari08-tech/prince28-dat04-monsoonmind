"""Database operations for generated document chunks."""

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from monsoonmind.db.models import Chunk, Document, Page


class ChunkRepository:
    """Persist chunks for one document and chunking strategy."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def existing_count(self, document_id: int, strategy: str) -> int:
        return int(
            await self.session.scalar(
                select(func.count(Chunk.id)).where(
                    Chunk.document_id == document_id,
                    Chunk.strategy == strategy,
                )
            )
            or 0
        )

    async def delete_strategy(self, document_id: int, strategy: str) -> None:
        await self.session.execute(
            delete(Chunk).where(
                Chunk.document_id == document_id,
                Chunk.strategy == strategy,
            )
        )

    async def get_pages(self, document_id: int):
        result = await self.session.execute(
            select(Page.page_no, Page.text, Page.headings)
            .where(Page.document_id == document_id)
            .order_by(Page.page_no)
        )
        return [
            (int(page_no), text or "", list(headings or []))
            for page_no, text, headings in result.all()
        ]

    async def save_chunks(
        self,
        document: Document,
        strategy: str,
        pieces: list,
        rebuild: bool = False,
    ) -> int:
        """Save chunks. Parent ordinal references become database IDs."""
        existing = await self.existing_count(document.id, strategy)

        if existing and not rebuild:
            return 0

        if rebuild:
            await self.delete_strategy(document.id, strategy)

        ordinal_to_id: dict[int, int] = {}
        metadata = dict(document.metadata_ or {})
        inserted = 0

        for piece in pieces:
            parent_id = ordinal_to_id.get(piece.parent) if piece.parent is not None else None

            row = Chunk(
                document_id=document.id,
                parent_id=parent_id,
                strategy=strategy,
                ordinal=piece.ordinal,
                kind=piece.kind,
                page_no=piece.page_no,
                page_end=piece.page_end,
                headings=piece.headings,
                metadata_=metadata,
                tokens=piece.tokens,
                sha256=piece.sha256,
                text=piece.text,
            )
            self.session.add(row)
            await self.session.flush()

            ordinal_to_id[piece.ordinal] = row.id
            inserted += 1

        return inserted
