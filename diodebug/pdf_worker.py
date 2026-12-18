"""Parse or render an untrusted PDF in a resource-limited child process."""

import io
import json
import resource
import sys
from contextlib import closing

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_TEXT_CHARS = 4_000_000
MAX_OUTPUT_BYTES = 25 * 1024 * 1024
MAX_IMAGE_BYTES = 4 * 1024 * 1024


def extract(raw):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("Password-protected PDFs are unsupported.")
    pages = len(reader.pages)
    if not 1 <= pages <= 1000:
        raise ValueError("PDF must contain 1–1,000 pages.")
    texts, remaining, truncated = [], MAX_TEXT_CHARS, False
    for page in reader.pages:
        if remaining <= 0:
            truncated = True
            break
        text = page.extract_text() or ""
        if len(text) > remaining:
            text, truncated = text[:remaining], True
        texts.append(text)
        remaining -= len(text)
    # Escape malformed Unicode to retain a valid, bounded JSON response.
    return json.dumps([pages, texts, truncated], ensure_ascii=False).encode(
        "utf-8", "backslashreplace"
    )


def render(raw, page_number):
    import pypdfium2 as pdfium

    with pdfium.PdfDocument(raw) as pdf, closing(pdf[page_number - 1]) as page:
        width, height = page.get_size()
        scale = min(1.6, 1600 / max(width, 1), 2000 / max(height, 1))
        with closing(page.render(scale=scale)) as bitmap:
            out = io.BytesIO()
            bitmap.to_pil().save(out, format="PNG")
    if out.tell() > MAX_IMAGE_BYTES:
        raise ValueError("Rendered page exceeds the image evidence limit.")
    return out.getvalue()


def main():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT_BYTES, MAX_OUTPUT_BYTES))
    if sys.platform.startswith("linux"):
        memory = 768 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    raw = sys.stdin.buffer.read(MAX_PDF_BYTES + 1)
    if len(raw) > MAX_PDF_BYTES:
        raise ValueError("PDF exceeds the document size limit.")
    if sys.argv[1] == "text":
        result = extract(raw)
    else:
        result = render(raw, int(sys.argv[2]))
    if len(result) > MAX_OUTPUT_BYTES:
        raise ValueError("PDF output exceeds the limit.")
    sys.stdout.buffer.write(result)


if __name__ == "__main__":
    main()
