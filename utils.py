import os
from docx import Document
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Image
from reportlab.lib.units import inch
from reportlab.lib import colors
from io import BytesIO


def ensure_output_dir(provider_patient_id):
    output_dir = os.path.join("appeals", provider_patient_id)
    os.makedirs(output_dir, exist_ok=True)
    return output_dir


def save_as_word(letter_text, filename):
    doc = Document()
    for line in letter_text.split("\n"):
        doc.add_paragraph(line)
    doc.save(filename)


def save_as_pdf(letter_text, filename):
    c = canvas.Canvas(filename, pagesize=LETTER)
    width, height = LETTER

    y = height - 50
    for line in letter_text.split("\n"):
        c.drawString(50, y, line)
        y -= 15
        if y < 50:
            c.showPage()
            y = height - 50
    c.save()


def save_as_pdf_mri(letter_text: str, filename: str, header_image_path: str | None = None):
    """
    Generate a PDF in an MRI letterhead style. If header_image_path exists,
    it will be placed at the top; otherwise it falls back to text-only.
    Placeholder inputs (like Service_Justification, Clinical_Findings, etc.) are rendered in bold.
    """
    try:
        os.makedirs(os.path.dirname(filename), exist_ok=True)
    except Exception:
        pass

    # If no header image, use the simple text PDF generator
    if not header_image_path or not os.path.exists(header_image_path):
        return save_as_pdf(letter_text, filename)

    doc = SimpleDocTemplate(
        filename,
        pagesize=LETTER,
        leftMargin=0.75 * inch,
        rightMargin=0.75 * inch,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
    )

    styles = getSampleStyleSheet()
    normal = styles["Normal"]
    normal.fontName = "Helvetica"
    normal.fontSize = 11
    normal.leading = 14

    story = []

    # Header image across the page width
    try:
        img = Image(header_image_path)
        img._restrictSize(doc.width, 1.9 * inch)
        story.append(img)
        story.append(Spacer(1, 0.25 * inch))
    except Exception:
        pass

    # Convert letter text to paragraphs; keep blank lines as spacers
    for raw_line in letter_text.split("\n"):
        line = raw_line.rstrip()
        if not line:
            story.append(Spacer(1, 0.16 * inch))
            continue
        story.append(Paragraph(line.replace("  ", " &nbsp;"), normal))

    doc.build(story)


def build_pdf_mri_bytes(letter_text: str, header_image_path: str | None = None) -> bytes:
    """Return an MRI-styled PDF as bytes for zipping without writing to disk.
    Placeholder inputs (like Service_Justification, Clinical_Findings, etc.) are rendered in bold.
    """
    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=LETTER,
        leftMargin=0.75 * inch,
        rightMargin=0.75 * inch,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
    )

    styles = getSampleStyleSheet()
    normal = styles["Normal"]
    normal.fontName = "Helvetica"
    normal.fontSize = 11
    normal.leading = 14

    story = []
    if header_image_path and os.path.exists(header_image_path):
        try:
            img = Image(header_image_path)
            img._restrictSize(doc.width, 1.9 * inch)
            story.append(img)
            story.append(Spacer(1, 0.25 * inch))
        except Exception:
            pass

    for raw_line in letter_text.split("\n"):
        line = raw_line.rstrip()
        if not line:
            story.append(Spacer(1, 0.16 * inch))
            continue
        story.append(Paragraph(line.replace("  ", " &nbsp;"), normal))

    doc.build(story)
    buf.seek(0)
    return buf.getvalue()






















