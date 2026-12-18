"""Pass only PDF bytes and fixed arguments to the parser process."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import BoundedSemaphore

from .pdf_worker import MAX_OUTPUT_BYTES, MAX_PDF_BYTES

SLOTS = BoundedSemaphore(2)
WORKER = Path(__file__).with_name("pdf_worker.py").resolve()


def run_pdf_worker(raw, operation, *args):
    if len(raw) > MAX_PDF_BYTES:
        raise ValueError("PDF exceeds the 20 MiB document limit.")
    if not SLOTS.acquire(blocking=False):
        raise ValueError("PDF processing is busy. Try again shortly.")
    try:
        with (
            tempfile.TemporaryDirectory(prefix="diodebug-pdf-") as directory,
            tempfile.TemporaryFile(dir=directory) as output,
        ):
            try:
                subprocess.run(
                    [sys.executable, "-I", str(WORKER), operation, *args],
                    input=raw,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    cwd=directory,
                    env={},
                    timeout=25,
                    check=True,
                )
            except (subprocess.SubprocessError, OSError) as exc:
                raise ValueError(
                    "PDF could not be processed within the supported limits."
                ) from exc
            output.seek(0)
            return output.read(MAX_OUTPUT_BYTES)
    finally:
        SLOTS.release()


def read_document(raw):
    return json.loads(run_pdf_worker(raw, "text"))


def render_page(raw, page):
    return run_pdf_worker(raw, "render", str(page))
