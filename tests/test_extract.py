import io

import pytest
from reportlab.pdfgen.canvas import Canvas

from app import extract as module
from app.extract import DOCX, OVERLAP_TOKENS, PDF, Block, UnreadableFile, count_tokens, detect_type, extract, make_chunks
from tests import files


def test_headings_become_a_path_and_pages_are_not_claimed():
    blocks, pages = extract(DOCX, files.word(files.nested_headings))
    assert pages is None
    assert [(block.section, block.page) for block in blocks] == [
        ("Leave policy", None), ("Leave policy > Maternity", None), ("Travel policy", None),
    ]


def test_pdf_page_numbers_count_blank_pages():
    blocks, pages = extract(PDF, files.drawn(files.with_blank_page))
    assert pages == 3 and [block.page for block in blocks] == [1, 3]


def failure(mime_type, content):
    with pytest.raises(UnreadableFile) as caught:
        extract(mime_type, content)
    assert caught.value.code in module.FAILURES
    return caught.value.code


def test_unreadable_files_say_why(monkeypatch):
    locked = files.drawn(lambda canvas: canvas.drawString(72, 700, "secret"), encrypt="password")
    assert failure(PDF, files.scan()) == "no_extractable_text"
    assert failure(PDF, locked) == "password_protected"
    assert failure(PDF, b"%PDF-1.4 nonsense") == "damaged_file"
    assert failure(DOCX, b"PK nonsense") == "damaged_file"
    assert failure(DOCX, files.word(lambda document: None)) == "no_extractable_text"
    monkeypatch.setattr(module, "MAX_PAGES", 2)
    assert failure(PDF, files.drawn(files.with_blank_page)) == "too_many_pages"
    monkeypatch.setattr(module, "MAX_UNZIPPED", 100)
    assert failure(DOCX, files.word(files.lists)) == "damaged_file"


def test_the_type_needs_both_the_name_and_the_content():
    pdf, word = files.scan(), files.word(files.lists)
    assert detect_type("A.PDF", pdf) == PDF
    assert detect_type("a.docx", word) == DOCX
    for name, content in [("a.docx", pdf), ("a.pdf", word), ("a.txt", b"hello"), ("a.pdf", b""), ("", pdf)]:
        assert detect_type(name, content) is None


def test_chunks_keep_to_the_limit_and_overlap():
    sentences = [f"Sentence number {n} explains one more rule about deliveries." for n in range(300)]
    blocks = [Block(" ".join(sentences[start:start + 100]), page=start // 100 + 1) for start in (0, 100, 200)]
    chunks = make_chunks(blocks)
    assert all(count_tokens(chunk.content) == chunk.token_count <= 512 for chunk in chunks)
    joined = "\n".join(chunk.content for chunk in chunks)
    assert all(sentence in joined for sentence in sentences)
    for before, after in zip(chunks, chunks[1:]):
        if before.page_start != after.page_start:
            continue
        shared = [line for line in after.content.splitlines() if line in before.content]
        assert 0 < sum(map(count_tokens, shared)) <= OVERLAP_TOKENS
    assert {chunk.page_start for chunk in chunks} == {1, 2, 3}


def test_a_chunk_stays_on_its_page():
    chunks = make_chunks([Block("One.", page=1), Block("Two.", page=2)])
    assert [(chunk.content, chunk.page_start, chunk.page_end) for chunk in chunks] == [("One.", 1, 1), ("Two.", 2, 2)]


def test_a_chunk_never_crosses_a_heading():
    chunks = make_chunks([Block("One.", section="A"), Block("Two.", section="B")])
    assert [(chunk.section_path, chunk.content) for chunk in chunks] == [("A", "One."), ("B", "Two.")]


@pytest.mark.parametrize("text", ["word " * 3000, "x" * 20_000, "假" * 5000, "|" * 2000])
def test_text_without_sentences_is_still_split(text):
    chunks = make_chunks([Block(text)])
    assert all(0 < chunk.token_count <= 512 for chunk in chunks)
    assert "".join("".join(chunk.content.split()) for chunk in chunks) == text.replace(" ", "")
