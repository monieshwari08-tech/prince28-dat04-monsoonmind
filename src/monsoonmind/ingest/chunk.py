"""Cut document pages into chunks that can be embedded, searched and cited.

Two comparable strategies:
- fixed: token-sized windows with overlap
- structure: pack document blocks by section boundaries
"""

import bisect
import hashlib
import re
from dataclasses import dataclass, field
from itertools import groupby

CHARS = 4
PARENT_TOKENS = 1200
MIN_TOKENS = 40

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^\s*(#{1,6})\s+(.+?)\s*#*\s*$")
BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def heading_title(text: str) -> str:
    return text.strip().strip("#").strip()


Pages = list[tuple[int, str, list[str]]]


def tokens(text: str) -> int:
    return max(1, len(text) // CHARS)


@dataclass
class Block:
    """One page block: paragraph, table, list or code."""

    kind: str
    text: str
    page_no: int
    headings: list[str]


@dataclass
class Piece:
    """A chunk before database storage."""

    ordinal: int
    kind: str
    text: str
    page_no: int
    page_end: int
    headings: list[str] = field(default_factory=list)
    parent: int | None = None

    @property
    def tokens(self) -> int:
        return tokens(self.text)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def heading_marks(
    pages: Pages,
) -> tuple[str, list[int], list[int], list[list[str]]]:
    """Join pages and track page and heading offsets."""
    parts, page_starts = [], []
    marks, paths = [0], [list(pages[0][2]) if pages else []]
    offset = 0
    in_code = False

    for _, text, start_path in pages:
        page_starts.append(offset)
        path = list(start_path)

        for line in text.splitlines(keepends=True):
            if FENCE.match(line):
                in_code = not in_code
            elif not in_code and (match := HEADING.match(line.rstrip("\n"))):
                level = len(match[1])
                path = path[: level - 1] + [heading_title(match[2])]
                marks.append(offset)
                paths.append(list(path))
            offset += len(line)

        parts.append(text)
        offset += 2

    return "\n\n".join(parts), page_starts, marks, paths


def chunk_fixed(pages: Pages, max_tokens: int = 400, overlap: int = 60) -> list[Piece]:
    """Create fixed-size windows with repeated overlap."""
    if max_tokens <= 0:
        raise ValueError("max_tokens must be positive")
    if overlap < 0 or overlap >= max_tokens:
        raise ValueError("overlap must be non-negative and smaller than chunk size")
    if not pages:
        return []

    text, page_starts, marks, paths = heading_marks(pages)
    page_numbers = [page_no for page_no, _, _ in pages]
    size = max_tokens * CHARS
    step = (max_tokens - overlap) * CHARS
    pieces, start = [], 0

    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            space = text.rfind(" ", start + size * 3 // 4, end)
            if space > start:
                end = space

        body = text[start:end].strip()
        if body:
            first_i = max(0, bisect.bisect_right(page_starts, start) - 1)
            last_i = max(0, bisect.bisect_right(page_starts, max(start, end - 1)) - 1)
            path_i = max(0, bisect.bisect_right(marks, start) - 1)
            pieces.append(
                Piece(
                    len(pieces),
                    "text",
                    body,
                    page_numbers[first_i],
                    page_numbers[last_i],
                    list(paths[path_i]),
                )
            )

        if end >= len(text):
            break

        start = max(start + 1, end - (size - step))
        next_space = text.find(" ", start, start + 40)
        if next_space > start:
            start = next_space + 1

    return pieces


def split_blocks(text: str, in_code: bool = False) -> tuple[list[tuple[str, str]], bool]:
    """Split a page into heading, code, table, list and paragraph blocks."""
    output = []
    kind = "code" if in_code else ""
    lines = []

    def flush():
        nonlocal kind, lines
        body = "\n".join(lines).strip("\n")
        if body.strip():
            output.append((kind, body))
        kind, lines = "", []

    for line in text.splitlines():
        if kind == "code":
            lines.append(line)
            if FENCE.match(line) and len(lines) > 1:
                flush()
        elif FENCE.match(line):
            flush()
            kind, lines = "code", [line]
        elif HEADING.match(line):
            flush()
            output.append(("heading", line.strip()))
        elif not line.strip():
            flush()
        else:
            is_table = line.lstrip().startswith("|")
            new_kind = "table" if is_table else "list" if BULLET.match(line) else "text"
            if kind == "list" and new_kind == "text":
                new_kind = "list"
            if kind and new_kind != kind:
                flush()
            kind = new_kind
            lines.append(line)

    still_in_code = kind == "code"
    flush()
    return output, still_in_code


def to_blocks(pages: Pages) -> list[Block]:
    """Convert pages into blocks with page numbers and section paths."""
    blocks, in_code = [], False

    for page_no, text, start_path in pages:
        path = list(start_path)
        waiting = []
        pieces, in_code = split_blocks(text, in_code)

        for kind, piece in pieces:
            if kind == "heading":
                match = HEADING.match(piece)
                if match:
                    level = len(match[1])
                    path = path[: level - 1] + [heading_title(match[2])]
                waiting.append(piece)
                continue

            body = "\n\n".join([*waiting, piece])
            blocks.append(Block(kind, body, page_no, list(path)))
            waiting = []

        if waiting:
            blocks.append(Block("text", "\n\n".join(waiting), page_no, list(path)))

    return blocks


def split_long(text: str, max_tokens: int) -> list[str]:
    """Split long paragraphs at sentence boundaries, then at words."""
    limit = max_tokens * CHARS
    parts, current = [], ""

    for sentence in SENTENCE_END.split(text):
        while len(sentence) > limit:
            cut = sentence.rfind(" ", limit // 2, limit)
            cut = cut if cut > 0 else limit
            if current:
                parts.append(current)
                current = ""
            parts.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()

        if current and len(current) + 1 + len(sentence) > limit:
            parts.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()

    if current:
        parts.append(current)
    return parts


def split_rows(block: Block, max_tokens: int) -> list[str]:
    """Split long lists or huge tables between rows; repeat table headers."""
    lines = block.text.split("\n")
    is_table = block.kind == "table" and len(lines) > 2
    header = lines[:2] if is_table else []
    rows = lines[2:] if header else lines
    parts, current = [], list(header)

    for row in rows:
        if len(current) > len(header) and tokens("\n".join([*current, row])) > max_tokens:
            parts.append("\n".join(current))
            current = list(header)
        current.append(row)

    if len(current) > len(header):
        parts.append("\n".join(current))
    return parts


def merge_tiny(
    units: list[tuple[str, str, int, int]], max_tokens: int
) -> list[tuple[str, str, int, int]]:
    """Merge tiny neighbouring units when the combined size remains reasonable."""
    merged = []

    for unit in units:
        if (
            merged
            and min(tokens(unit[1]), tokens(merged[-1][1])) < MIN_TOKENS
            and tokens(merged[-1][1]) + tokens(unit[1]) <= max_tokens * 5 // 4
        ):
            previous = merged.pop()
            kind = previous[0] if previous[0] == unit[0] else "text"
            unit = (
                kind,
                f"{previous[1]}\n\n{unit[1]}",
                previous[2],
                unit[3],
            )
        merged.append(unit)

    return merged


def section_units(blocks: list[Block], max_tokens: int) -> list[tuple[str, str, int, int]]:
    """Pack blocks in one section into chunks."""
    units, run = [], []

    def flush():
        if run:
            kinds = {block.kind for block in run}
            kind = kinds.pop() if len(kinds) == 1 else "text"
            units.append(
                (
                    kind,
                    "\n\n".join(block.text for block in run),
                    run[0].page_no,
                    run[-1].page_no,
                )
            )
            run.clear()

    for block in blocks:
        size = tokens(block.text)

        if size > max_tokens:
            flush()
            if block.kind == "text":
                parts = split_long(block.text, max_tokens)
            elif block.kind == "list" or size > max_tokens * 3:
                parts = split_rows(block, max_tokens)
            else:
                parts = [block.text]

            units.extend((block.kind, part, block.page_no, block.page_no) for part in parts)
            continue

        if run and sum(tokens(item.text) for item in run) + size > max_tokens:
            flush()
        run.append(block)

    flush()
    return merge_tiny(units, max_tokens)


def chunk_structure(pages: Pages, max_tokens: int = 400, overlap: int = 0) -> list[Piece]:
    """Pack blocks by section; overlap is unused for this strategy."""
    if max_tokens <= 0:
        raise ValueError("max_tokens must be positive")

    pieces = []
    blocks = to_blocks(pages)

    for path, group in groupby(blocks, key=lambda block: tuple(block.headings)):
        units = section_units(list(group), max_tokens)
        families, family, size = [], [], 0

        for unit in units:
            unit_size = tokens(unit[1])
            if family and size + unit_size > PARENT_TOKENS:
                families.append(family)
                family, size = [], 0
            family.append(unit)
            size += unit_size

        if family:
            families.append(family)

        for family in families:
            parent = None
            if len(family) > 1:
                parent = len(pieces)
                parent_text = "\n\n".join(unit[1] for unit in family)
                pieces.append(
                    Piece(
                        parent,
                        "parent",
                        parent_text,
                        family[0][2],
                        family[-1][3],
                        list(path),
                    )
                )

            for kind, text, first, last in family:
                pieces.append(
                    Piece(
                        len(pieces),
                        kind,
                        text,
                        first,
                        last,
                        list(path),
                        parent,
                    )
                )

    return pieces


STRATEGIES = {"fixed": chunk_fixed, "structure": chunk_structure}


def chunk_pages(
    pages: Pages,
    strategy: str = "structure",
    max_tokens: int = 400,
    overlap: int = 60,
) -> list[Piece]:
    """Chunk pages using the requested strategy."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy!r}: use one of {sorted(STRATEGIES)}")
    return STRATEGIES[strategy](pages, max_tokens, overlap)
