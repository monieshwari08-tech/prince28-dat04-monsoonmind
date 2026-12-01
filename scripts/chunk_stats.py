"""Show chunk statistics and deterministic spot checks."""

import argparse
import asyncio
import random
from pathlib import Path

from sqlalchemy import func, select

from monsoonmind.config import get_settings
from monsoonmind.db.models import Chunk, Document
from monsoonmind.db.session import make_engine, make_sessionmaker

NOTES = Path("NOTES.md")
START = "<!-- chunks:start -->"
END = "<!-- chunks:end -->"


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--spot", type=int, default=3)
    parser.add_argument("--strategy", choices=["structure", "fixed"])
    parser.add_argument("--seed", type=int, default=11)
    args = parser.parse_args()

    strategies = [args.strategy] if args.strategy else ["structure", "fixed"]
    engine = make_engine(get_settings())
    factory = make_sessionmaker(engine)

    try:
        async with factory() as session:
            result = await session.execute(
                select(
                    Chunk.strategy,
                    func.count(Chunk.id),
                    func.count(func.distinct(Chunk.document_id)),
                    func.avg(Chunk.tokens),
                    func.sum(Chunk.tokens),
                    func.min(Chunk.tokens),
                    func.max(Chunk.tokens),
                )
                .group_by(Chunk.strategy)
                .order_by(Chunk.strategy)
            )
            stats = result.all()

            print("\nCHUNK STATISTICS")
            print("strategy | documents | chunks | avg tokens | total tokens | min | max")
            for row in stats:
                strategy, count, docs, avg, total, minimum, maximum = row
                print(
                    f"{strategy:9} | {docs:9} | {count:6} | "
                    f"{float(avg or 0):10.1f} | {int(total or 0):12} | "
                    f"{minimum or 0:3} | {maximum or 0:3}"
                )

            print("\nTOKEN HISTOGRAM")
            for strategy in strategies:
                rows = (
                    (await session.execute(select(Chunk.tokens).where(Chunk.strategy == strategy)))
                    .scalars()
                    .all()
                )

                buckets = {
                    "0-49": sum(t < 50 for t in rows),
                    "50-199": sum(50 <= t < 200 for t in rows),
                    "200-400": sum(200 <= t <= 400 for t in rows),
                    "over 400": sum(t > 400 for t in rows),
                }
                print(f"\n[{strategy}] median={sorted(rows)[len(rows) // 2] if rows else 0}")
                for label, count in buckets.items():
                    print(f"{label:10} {count}")

            print(f"\nSPOT CHECKS (seed={args.seed}, count={args.spot})")
            for strategy in strategies:
                rng = random.Random(args.seed)
                result = await session.execute(
                    select(Chunk, Document.title)
                    .join(Document, Chunk.document_id == Document.id)
                    .where(
                        Chunk.strategy == strategy,
                        Chunk.parent_id.is_(None),
                    )
                    .order_by(Chunk.id)
                )
                rows = result.all()
                chosen = rng.sample(rows, min(args.spot, len(rows)))

                print(f"\n[{strategy}]")
                for number, (chunk, title) in enumerate(chosen, 1):
                    headings = " > ".join(chunk.headings or []) or "(no section)"
                    preview = " ".join((chunk.text or "").split())[:300]
                    print(
                        f"\n#{number} document={title} page={chunk.page_no} "
                        f"section={headings} tokens={chunk.tokens}\n{preview}"
                    )

            table = [
                START,
                "| Strategy | Documents | Chunks | Avg tokens | Total tokens |",
                "|---|---:|---:|---:|---:|",
            ]
            found = {row[0]: row for row in stats}
            for strategy in ("structure", "fixed"):
                row = found.get(strategy)
                if row:
                    _, count, docs, avg, total, _, _ = row
                    table.append(
                        f"| {strategy} | {docs} | {count} | "
                        f"{float(avg or 0):.1f} | {int(total or 0)} |"
                    )
                else:
                    table.append(f"| {strategy} | 0 | 0 | 0 | 0 |")
            table.append(END)

            replacement = "\n".join(table)
            content = NOTES.read_text(encoding="utf-8") if NOTES.exists() else ""
            if START in content and END in content:
                before = content.split(START, 1)[0]
                after = content.split(END, 1)[1]
                content = before + replacement + after
            else:
                content += "\n\n## Chunk strategy comparison\n\n" + replacement + "\n"
            NOTES.write_text(content, encoding="utf-8")
            print("\nWritten to NOTES.md between the chunks markers.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
