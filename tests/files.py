"""Makes the varied PDF and Word files for the tests. All of the content is made up."""
import io

import docx
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A3, A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    BaseDocTemplate, Frame, ListFlowable, PageBreak, PageTemplate, Paragraph, SimpleDocTemplate, Table,
)

STYLES = getSampleStyleSheet()
FILLER = "Staff agree each change with their manager before it starts. "


def pdf(*story, size=A4, columns=1, **options) -> bytes:
    file = io.BytesIO()
    if columns == 1:
        SimpleDocTemplate(file, pagesize=size, **options).build(list(story))
    else:
        width = (size[0] - 100) / columns
        frames = [Frame(50 + width * n, 50, width - 10, size[1] - 100) for n in range(columns)]
        BaseDocTemplate(file, pagesize=size, pageTemplates=[PageTemplate(frames=frames)]).build(list(story))
    return file.getvalue()


def drawn(draw, **options) -> bytes:
    file = io.BytesIO()
    canvas = Canvas(file, **options)
    draw(canvas)
    canvas.save()
    return file.getvalue()


def text(content, style="BodyText") -> Paragraph:
    return Paragraph(content, STYLES[style])


def word(build) -> bytes:
    document = docx.Document()
    build(document)
    file = io.BytesIO()
    document.save(file)
    return file.getvalue()


def scan() -> bytes:
    page = Image.new("L", (800, 1100), 255)
    ImageDraw.Draw(page).text((80, 80), "SIGNED AGREEMENT 0192", fill=0, font=ImageFont.load_default(size=30))
    file = io.BytesIO()
    page.save(file, "PDF")
    return file.getvalue()


def rotated(canvas):
    canvas.setPageRotation(90)
    canvas.drawString(72, 700, "The rotated page sets the delivery day as Thursday.")


def with_blank_page(canvas):
    canvas.drawString(72, 700, "Opening page of the lease.")
    canvas.showPage()
    canvas.showPage()
    canvas.drawString(72, 700, "The rent is due on the fifth.")


def form(canvas):
    canvas.drawString(72, 700, "Vehicle request form. Return it to the transport office.")
    canvas.acroForm.textfield(name="driver", x=72, y=640, width=200, height=20)


def nested_headings(document):
    document.add_heading("Leave policy", 1)
    document.add_paragraph("This policy covers all staff.")
    document.add_heading("Maternity", 2)
    document.add_paragraph("Mothers receive fourteen weeks.")
    document.add_heading("Travel policy", 1)
    document.add_paragraph("Book trains before flights.")


def price_table(document):
    document.add_paragraph("Price list")
    table = document.add_table(rows=0, cols=3)
    for values in (("Item", "Code", "Price"), ("Maize flour", "FL-201", "1,740"), ("Rice", "RC-110", "5,280")):
        for cell, value in zip(table.add_row().cells, values):
            cell.text = value


def merged_cells(document):
    table = document.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(0, 2)).text = "Shift rota for March"
    for cell, value in zip(table.rows[1].cells, ("Early", "Late", "Night")):
        cell.text = value


def lists(document):
    for step in ("Switch off the mixer.", "Unplug it.", "Clean the blade."):
        document.add_paragraph(step, style="List Number")


def styled_runs(document):
    paragraph = document.add_paragraph("Never ")
    paragraph.add_run("lift").bold = True
    paragraph.add_run(" more than ").italic = True
    paragraph.add_run("25 kg alone.")


def long_word(document):
    for part in range(12):
        document.add_heading(f"Part {part}", 1)
        document.add_paragraph(FILLER * 40)
    document.add_paragraph("The final clause names Kisumu.")


# Twenty files, each with words that must come through extraction.
VARIED = {
    "simple.pdf": (pdf(text("Office hours are eight to five.")), "Office hours are eight to five"),
    "headings.pdf": (pdf(text("Safety", "Heading1"), text("Wear a helmet on site.")), "Wear a helmet on site"),
    "long.pdf": (pdf(*[text(FILLER * 12) for _ in range(120)], text("The last page names Nakuru.")), "names Nakuru"),
    "two-columns.pdf": (
        pdf(*[text(f"Rule {n}. " + FILLER * 2) for n in range(30)], columns=2),
        "Rule 7. Staff agree each change with their manager",
    ),
    "table.pdf": (pdf(Table([["Item", "Price"], ["Sugar", "6,150"]])), "Sugar"),
    "landscape.pdf": (pdf(text("Wide budget summary for June."), size=landscape(A3)), "budget summary for June"),
    "list.pdf": (pdf(ListFlowable([text("Check the oil."), text("Check the tyres.")])), "Check the tyres"),
    "swahili.pdf": (pdf(text("Wafanyakazi hupata siku ishirini za likizo.")), "siku ishirini za likizo"),
    "accents.pdf": (pdf(text("Le café de l'hôtel ferme à minuit — déjà réservé.")), "café de l'hôtel"),
    "rotated.pdf": (drawn(rotated), "delivery day as Thursday"),
    "blank-page.pdf": (drawn(with_blank_page), "rent is due on the fifth"),
    "form.pdf": (drawn(form), "Return it to the transport office"),
    "compressed.pdf": (drawn(rotated, pageCompression=1), "delivery day as Thursday"),
    "headings.docx": (word(nested_headings), "Mothers receive fourteen weeks"),
    "table.docx": (word(price_table), "Rice | RC-110 | 5,280"),
    "merged-cells.docx": (word(merged_cells), "Early | Late | Night"),
    "list.docx": (word(lists), "Clean the blade"),
    "styled.docx": (word(styled_runs), "Never lift more than 25 kg alone"),
    "long.docx": (word(long_word), "final clause names Kisumu"),
    "chinese.docx": (word(lambda document: document.add_paragraph("员工每年有二十天假期。")), "二十天假期"),
}
