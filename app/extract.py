"""Read text out of PDF and Word files, and split it into chunks that remember where they came from."""
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

import docx
import pypdfium2 as pdfium
from docx.table import Table

from app.config import MAX_PAGES

PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME_TYPES = {".pdf": PDF, ".docx": DOCX}

MAX_UNZIPPED = 200 * 1024 * 1024
CHUNK_TOKENS = 512
OVERLAP_TOKENS = 64

# What a person sees for each code saved on a failed job.
FAILURES = {
    "no_extractable_text": "This looks like a scanned file. Upload a version with selectable text.",
    "password_protected": "This file is locked with a password. Upload an unlocked copy.",
    "damaged_file": "This file is damaged and can't be read.",
    "too_many_pages": f"Files can have up to {MAX_PAGES} pages. Split this one and upload the parts.",
    "file_missing": "The original file is no longer in storage. Delete this document and upload it again.",
    "storage_unavailable": "File storage couldn't be reached. Try processing the document again.",
    "embedding_unavailable": "Gemini couldn't be reached or its limit was used up. Try processing the document again.",
    "embedding_refused": "Gemini refused the request. Ask whoever runs this service to check its key and settings.",
    "worker_stopped": "Processing kept stopping part-way. Try again, or upload a simpler version of the file.",
    "internal_error": "Something went wrong on our side while reading this file.",
}


class UnreadableFile(Exception):
    """Trying again won't help. The code is one of FAILURES."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass
class Block:
    """A stretch of text from one page of a PDF, or from under one heading of a Word file."""

    text: str
    page: int | None = None
    section: str | None = None


@dataclass
class ChunkText:
    content: str
    token_count: int
    page_start: int | None
    page_end: int | None
    section_path: str | None


def detect_type(filename: str, content: bytes) -> str | None:
    """The file's type when its name and its content agree, otherwise None."""
    mime_type = MIME_TYPES.get(Path(filename).suffix.lower())
    if mime_type == PDF and b"%PDF-" in content[:1024]:
        return PDF
    if mime_type == DOCX:
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                return DOCX if "word/document.xml" in archive.namelist() else None
        except zipfile.BadZipFile:
            return None
    return None


def extract(mime_type: str, content: bytes) -> tuple[list[Block], int | None]:
    """The file's text, and its number of pages if it's a PDF."""
    blocks, pages = read_pdf(content) if mime_type == PDF else (read_docx(content), None)
    # PostgreSQL text can't hold NUL characters, which some files contain.
    blocks = [Block(block.text.replace("\0", "").strip(), block.page, block.section) for block in blocks]
    blocks = [block for block in blocks if any(letter.isalnum() for letter in block.text)]
    if not blocks:
        raise UnreadableFile("no_extractable_text")
    return blocks, pages


def read_pdf(content: bytes) -> tuple[list[Block], int]:
    try:
        pdf = pdfium.PdfDocument(content)
    except pdfium.PdfiumError as error:
        raise UnreadableFile("password_protected" if "password" in str(error).lower() else "damaged_file") from None

    with pdf:
        if len(pdf) > MAX_PAGES:
            raise UnreadableFile("too_many_pages")
        blocks = []
        for index in range(len(pdf)):
            page = pdf[index]
            # PDFium marks a word split across two lines with U+FFFE or U+0002.
            text = re.sub(r"[\ufffe\x02]\s*", "", page.get_textpage().get_text_range())
            blocks.append(Block(text, page=index + 1))
            page.close()
        return blocks, len(pdf)


def read_docx(content: bytes) -> list[Block]:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(file.file_size for file in archive.infolist()) > MAX_UNZIPPED:
                raise UnreadableFile("damaged_file")
        document = docx.Document(io.BytesIO(content))
    except UnreadableFile:
        raise
    except Exception:  # python-docx raises whatever its XML and zip readers happen to raise
        raise UnreadableFile("damaged_file") from None

    blocks = [Block("")]
    headings: list[tuple[int, str]] = []
    for item in document.iter_inner_content():
        if isinstance(item, Table):
            blocks[-1].text += "".join(f"{table_row(row)}\n" for row in item.rows)
            continue
        level = re.fullmatch(r"Heading (\d)", item.style.name if item.style else "")
        if level and item.text.strip():
            headings = [heading for heading in headings if heading[0] < int(level[1])]
            headings.append((int(level[1]), " ".join(item.text.split())))
            blocks.append(Block("", section=" > ".join(name for _, name in headings)))
        blocks[-1].text += item.text + "\n"
    # A heading with nothing under it says nothing: its name is in the path of the sections below it.
    return [block for block in blocks if not block.section or "\n" in block.text.strip()]


def table_row(row) -> str:
    cells = []
    for cell in row.cells:
        text = " ".join(cell.text.split())
        if not cells or cells[-1] != text:  # a merged cell is repeated for each column it covers
            cells.append(text)
    return " | ".join(cells)


def count_tokens(text: str) -> int:
    """An estimate: about one token for every six letters of a word, and one for each symbol.

    Gemini's own count needs a network call per chunk. The limit is far below what the model accepts, so close is enough.
    """
    return sum((len(piece) + 5) // 6 for piece in re.findall(r"\w+|[^\w\s]", text))


def split_long(sentence: str) -> list[str]:
    """Break text with no sentence ends, such as a wide table, between words."""
    pieces, current, size = [], [], 0
    for word in sentence.split():
        # A "word" can be a whole line in languages that don't use spaces.
        for part in (word[start:start + CHUNK_TOKENS] for start in range(0, len(word), CHUNK_TOKENS)):
            tokens = count_tokens(part)
            if current and size + tokens > CHUNK_TOKENS:
                pieces.append(" ".join(current))
                current, size = [], 0
            current.append(part)
            size += tokens
    return [*pieces, " ".join(current)] if current else pieces


def make_chunks(blocks: list[Block]) -> list[ChunkText]:
    """Join whole sentences into overlapping chunks. A chunk can run over a page break but not over a heading."""
    chunks: list[ChunkText] = []
    current: list[tuple[str, int, int | None]] = []  # sentence, tokens, page
    section = None

    def finish() -> None:
        if current:
            pages = [page for _, _, page in current if page]
            chunks.append(ChunkText(
                "\n".join(text for text, _, _ in current), sum(tokens for _, tokens, _ in current),
                min(pages, default=None), max(pages, default=None), section,
            ))

    for block in blocks:
        if block.section != section:
            finish()
            current, section = [], block.section
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", block.text):
            for piece in split_long(sentence):
                tokens = count_tokens(piece)
                if current and sum(size for _, size, _ in current) + tokens > CHUNK_TOKENS:
                    finish()
                    # Repeat the last sentences, so an idea split between two chunks is found from either.
                    kept, room = [], min(OVERLAP_TOKENS, CHUNK_TOKENS - tokens)
                    for previous in reversed(current):
                        if previous[1] > room:
                            break
                        kept.insert(0, previous)
                        room -= previous[1]
                    current = kept
                current.append((piece, tokens, block.page))
    finish()
    return chunks
