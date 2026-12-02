"""Generate the Day 10 ingestion report from PostgreSQL."""

import asyncio
from pathlib import Path

from sqlalchemy import text

from monsoonmind.config import get_settings
from monsoonmind.db.session import make_engine


async def main() -> None:
    engine = make_engine(get_settings())

    async with engine.connect() as conn:
        summary = (
            (
                await conn.execute(
                    text(
                        """
                    SELECT
                        COUNT(*) AS total_documents,
                        COALESCE(SUM(page_count), 0) AS total_pages
                    FROM (
                        SELECT d.id, COUNT(p.id) AS page_count
                        FROM documents d
                        LEFT JOIN pages p ON p.document_id = d.id
                        GROUP BY d.id
                    ) document_pages
                    """
                    )
                )
            )
            .mappings()
            .one()
        )

        job_stats = (
            (
                await conn.execute(
                    text(
                        """
                    SELECT
                        COUNT(*) AS jobs,
                        COALESCE(SUM(requested), 0) AS requested
                    FROM ingest_jobs
                    """
                    )
                )
            )
            .mappings()
            .one()
        )

        item_stats = (
            (
                await conn.execute(
                    text(
                        """
                    SELECT
                        COUNT(*) AS total_items,
                        COUNT(*) FILTER (WHERE status = 'done') AS done,
                        COUNT(*) FILTER (WHERE status = 'failed') AS failed,
                        COUNT(*) FILTER (WHERE status = 'queued') AS queued,
                        COUNT(*) FILTER (WHERE status = 'running') AS running,
                        COALESCE(SUM(pages), 0) AS item_pages
                    FROM ingest_items
                    """
                    )
                )
            )
            .mappings()
            .one()
        )

        failure_count = await conn.scalar(text("SELECT COUNT(*) FROM parse_failures"))

        token_count = await conn.scalar(
            text("""
                SELECT COALESCE(SUM(tokens), 0)
                FROM chunks
                WHERE strategy = :strategy AND kind != 'parent'
            """),
            {"strategy": get_settings().chunk_strategy},
        )

        elapsed_seconds = await conn.scalar(
            text("""
                SELECT COALESCE(SUM(job_seconds), 0)
                FROM (
                    SELECT EXTRACT(
                        EPOCH FROM (MAX(i.updated_at) - MIN(j.created_at))
                    ) AS job_seconds
                    FROM ingest_items i
                    JOIN ingest_jobs j ON j.id = i.job_id
                    WHERE i.status = 'done'
                    GROUP BY j.id, j.created_at
                ) AS job_durations
            """)
        )

    await engine.dispose()

    report = f"""# D10 - Ingestion as Background Jobs

Generated from the PostgreSQL database.

## Ingestion summary

- Documents currently stored: {summary["total_documents"]}
- Parsed pages currently stored: {summary["total_pages"]}
- Ingestion jobs recorded: {job_stats["jobs"]}
- Items requested across jobs: {job_stats["requested"]}
- Items processed: {item_stats["total_items"]}
- Done: {item_stats["done"]}
- Failed: {item_stats["failed"]}
- Queued: {item_stats["queued"]}
- Running: {item_stats["running"]}
- Pages reported by ingestion items: {item_stats["item_pages"]}
- Chunk tokens (active strategy, excluding parents): {token_count}
- Estimated elapsed time across recorded jobs: {elapsed_seconds / 60:.1f} minutes
- Parse failures recorded: {failure_count}

## Notes

- Counts represent the database state when this report was generated.
- Historical job totals may include repeated ingestion attempts.
- Document count is based on distinct database document IDs.
- Review the worker kill/resume test separately and record its evidence in NOTES.md.
"""

    output = Path("docs/INGEST_REPORT.md")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(report, encoding="utf-8")
    print(f"Report written to {output}")


if __name__ == "__main__":
    asyncio.run(main())
