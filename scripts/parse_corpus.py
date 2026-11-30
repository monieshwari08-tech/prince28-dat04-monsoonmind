"""Parse downloaded corpus files into Postgres, page by page."""

import asyncio
import json
from pathlib import Path

from monsoonmind.config import get_settings
from monsoonmind.db.session import make_engine, make_sessionmaker
from monsoonmind.ingest.parse import detect_suffix, parse_pages
from monsoonmind.ingest.store import record_failure, store_parsed_document

MANIFEST = Path("data/manifest.jsonl")


async def main() -> None:
    settings = get_settings()
    rows = [
        json.loads(line)
        for line in MANIFEST.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    engine = make_engine(settings)
    session_factory = make_sessionmaker(engine)

    inserted = updated = skipped = failures = 0

    try:
        for row in rows:
            if row.get("status") != "downloaded":
                skipped += 1
                continue

            path = Path(row.get("path", ""))
            if not path.is_file():
                skipped += 1
                continue

            try:
                pages = parse_pages(path)
                total_chars = sum(len(page["text"]) for page in pages)

                if total_chars < 50:
                    reason = "no_text_layer" if detect_suffix(path) == ".pdf" else "empty"
                    async with session_factory() as session, session.begin():
                        await record_failure(
                            session,
                            row,
                            reason,
                            f"Extracted only {total_chars} characters from {path}",
                        )
                    failures += 1
                    continue

            except Exception as exc:
                reason = "encrypted" if "password" in str(exc).lower() else "corrupt"
                async with session_factory() as session, session.begin():
                    await record_failure(session, row, reason, repr(exc))
                failures += 1
                continue

            async with session_factory() as session, session.begin():
                result = await store_parsed_document(
                    session,
                    row,
                    path,
                    pages,
                )

            if result == "inserted":
                inserted += 1
            elif result == "updated":
                updated += 1
            else:
                skipped += 1

    finally:
        await engine.dispose()

    print(
        f"manifest={len(rows)} inserted={inserted} updated={updated} "
        f"skipped={skipped} failures={failures}"
    )


if __name__ == "__main__":
    asyncio.run(main())
