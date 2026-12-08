"""Extração de texto de HTML e de ficheiros (PDF, Word, PowerPoint, texto)."""
import io
import logging
import re
import unicodedata
import zipfile

from bs4 import BeautifulSoup

log = logging.getLogger(__name__)
logging.getLogger("pypdf").setLevel(logging.ERROR)

TEXT_EXT = {".pdf", ".docx", ".pptx", ".txt", ".md", ".html", ".htm", ".odt", ".csv", ".rtf"}


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    # Mantém os links visíveis (vídeos, leituras externas, etc.).
    for a in soup.find_all("a", href=True):
        href = a["href"]
        label = a.get_text(" ", strip=True)
        if href.startswith("http") and href not in label:
            a.replace_with(f"{label} ({href})" if label else href)
    for img in soup.find_all("img"):
        alt = (img.get("alt") or "").strip()
        img.replace_with(f"[imagem: {alt}]" if alt else "")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for li in soup.find_all("li"):
        li.insert_before("\n• ")
    for h in soup.find_all(re.compile("^h[1-6]$")):
        h.insert_before("\n\n## ")
        h.insert_after("\n")
    text = soup.get_text()
    return tidy(text)


def tidy(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\xa0", " ").replace("\r", "")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def wanted(filename: str) -> bool:
    name = filename.lower()
    return any(name.endswith(ext) for ext in TEXT_EXT)


OCR_PENDING = "[PDF digitalizado — o texto está a ser extraído por OCR e fica disponível em breve]"


def file_to_text(filename: str, data: bytes, ocr: bool = True) -> str:
    name = filename.lower()
    try:
        if name.endswith(".pdf"):
            return _pdf(data, ocr)
        if name.endswith(".docx"):
            return _docx(data)
        if name.endswith(".pptx"):
            return _pptx(data)
        if name.endswith(".odt"):
            return _odt(data)
        if name.endswith((".html", ".htm")):
            return html_to_text(data.decode("utf-8", "replace"))
        if name.endswith((".txt", ".md", ".csv", ".rtf")):
            return tidy(data.decode("utf-8", "replace"))
    except Exception as e:  # ficheiro corrompido ou protegido
        log.warning("falhou extrair %s: %s", filename, e)
        return f"[não foi possível extrair o texto deste ficheiro: {e.__class__.__name__}]"
    return ""


def _pdf(data: bytes, ocr: bool = True) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    pages = []
    for i, page in enumerate(reader.pages, 1):
        t = page.extract_text() or ""
        if t.strip():
            pages.append(f"[página {i}]\n{t}")
    if not pages or sum(len(p) for p in pages) < 40 * len(reader.pages):
        if not ocr:
            return OCR_PENDING
        text = _ocr_pdf(data, len(reader.pages))
        if text:
            return text
    if not pages:
        return "[PDF sem texto extraível — provavelmente digitalizado como imagem]"
    return tidy("\n\n".join(pages))


OCR_MAX_PAGES = 200
_ocr_slots = __import__("threading").Semaphore(3)  # OCR é pesado: no máximo 3 páginas em paralelo


def _ocr_pdf(data: bytes, npages: int) -> str:
    """OCR em português para PDFs digitalizados (precisa de pdftoppm e tesseract)."""
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path

    if not (shutil.which("pdftoppm") and shutil.which("tesseract")):
        return ""
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        pdf = Path(tmp) / "in.pdf"
        pdf.write_bytes(data)
        last = min(npages, OCR_MAX_PAGES)
        for i in range(1, last + 1):
            img = Path(tmp) / f"p{i}"
            try:
                with _ocr_slots:
                    subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", "-f", str(i), "-l", str(i),
                                    "-singlefile", str(pdf), str(img)], check=True, capture_output=True, timeout=180)
                    r = subprocess.run(["tesseract", f"{img}.png", "-", "-l", "por+eng", "--psm", "3"],
                                       capture_output=True, text=True, timeout=300,
                                       env={**__import__("os").environ, "OMP_THREAD_LIMIT": "1"})
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as e:
                log.warning("OCR falhou na página %s: %s", i, e.__class__.__name__)
                out.append(f"[página {i}: OCR falhou]")
                continue
            if r.stdout.strip():
                out.append(f"[página {i}]\n{r.stdout}")
    if not out:
        return ""
    note = "[texto obtido por OCR — pode ter pequenos erros]"
    if npages > last:
        note += f" [só as primeiras {last} de {npages} páginas]"
    return note + "\n\n" + tidy("\n\n".join(out))


def _docx(data: bytes) -> str:
    import docx
    d = docx.Document(io.BytesIO(data))
    parts = []
    for p in d.paragraphs:
        if p.text.strip():
            prefix = "## " if p.style is not None and p.style.name.lower().startswith(("heading", "título")) else ""
            parts.append(prefix + p.text)
    for table in d.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return tidy("\n".join(parts))


def _pptx(data: bytes) -> str:
    from pptx import Presentation
    prs = Presentation(io.BytesIO(data))
    out = []
    for i, slide in enumerate(prs.slides, 1):
        texts = []
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                texts.append(shape.text_frame.text)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
            texts.append("Notas: " + slide.notes_slide.notes_text_frame.text)
        if texts:
            out.append(f"[diapositivo {i}]\n" + "\n".join(texts))
    return tidy("\n\n".join(out))


def _odt(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read("content.xml").decode("utf-8", "replace")
    soup = BeautifulSoup(xml, "html.parser")
    return tidy("\n".join(p.get_text() for p in soup.find_all(["text:p", "text:h"])))
