"""
Load any supported file into LangChain Documents.

Every format goes through a LangChain document loader, so the ingestion
pipeline always gets the same structure back: a list of Documents with
'page_content' and 'metadata'.
  - PDF, DOCX, MD: SOPMarkdownLoader (below) converts the file to Markdown with
    sop_parsers, keeping the headings that the pipeline splits on.
    LangChain's own PDF/Word loaders return plain text without headings.
  - CSV: CSVLoader, one Document per row ("column: value" lines).
  - SQL, TXT: TextLoader, one Document with the whole file.

CSVLoader and TextLoader are small loaders written here on langchain_core,
because the langchain-community package that ships them is being retired.

Preview what a file loads into:
    python scripts/document_loaders.py data/sops/SOP-002_escalation_tiers.pdf
"""

from __future__ import annotations

import csv
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path, PurePath

from langchain_core.document_loaders import BaseLoader
from langchain_core.documents import Document

from exception import UnsupportedFormatError
from sop_parsers import to_markdown


class SOPMarkdownLoader(BaseLoader):
    """LangChain loader for PDF, DOCX and MD files that keeps their headings as Markdown."""

    def __init__(self, file_path: str | Path) -> None:
        self.file_path = Path(file_path)

    def lazy_load(self) -> Iterator[Document]:
        text = to_markdown(self.file_path.name, self.file_path.read_bytes())
        yield Document(page_content=text, metadata={"format": "markdown"})


class TextLoader(BaseLoader):
    """LangChain loader for plain text files (.sql, .txt): one Document per file."""

    def __init__(self, file_path: str | Path) -> None:
        self.file_path = Path(file_path)

    def lazy_load(self) -> Iterator[Document]:
        yield Document(page_content=_read_text(self.file_path))


class CSVLoader(BaseLoader):
    """LangChain loader for CSV files: one Document per row, as 'column: value' lines."""

    def __init__(self, file_path: str | Path) -> None:
        self.file_path = Path(file_path)

    def lazy_load(self) -> Iterator[Document]:
        rows = csv.DictReader(_read_text(self.file_path).splitlines())
        for i, row in enumerate(rows):
            content = "\n".join(f"{column}: {value}" for column, value in row.items())
            yield Document(page_content=content, metadata={"row": i})


def _read_text(path: Path) -> str:
    """Read a text file as UTF-8, falling back to Windows-1252 (common in Excel exports)."""
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


# File extension -> LangChain loader class that reads a file path
LOADERS: dict[str, Callable[[str], BaseLoader]] = {
    ".pdf": SOPMarkdownLoader,
    ".docx": SOPMarkdownLoader,
    ".md": SOPMarkdownLoader,
    ".csv": CSVLoader,
    ".sql": TextLoader,
    ".txt": TextLoader,
}
SUPPORTED_EXTENSIONS = tuple(LOADERS)


def load_file(name: str, data: bytes) -> list[Document]:
    """Turn one file's bytes into LangChain Documents, picking the loader by extension."""
    ext = PurePath(name).suffix.lower()
    if ext == ".doc":
        raise UnsupportedFormatError(
            f"{name}: old Word .doc format is not supported. Open it in Word and save as .docx or PDF."
        )
    if ext not in LOADERS:
        raise UnsupportedFormatError(f"{name}: unsupported file type '{ext}'.")

    # LangChain loaders read from a path, and S3 files only exist in memory,
    # so write the bytes to a temporary file first
    with tempfile.TemporaryDirectory() as tmp_dir:
        path = Path(tmp_dir) / PurePath(name).name
        path.write_bytes(data)
        documents = LOADERS[ext](str(path)).load()
    print(documents)
    for doc in documents:
        # Replace the temporary path that the loader recorded with the real file name
        doc.metadata["source"] = name
    return documents


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python scripts/document_loaders.py <file>")
    file = Path(sys.argv[1])
    try:
        docs = load_file(file.name, file.read_bytes())
        print(docs)
    except UnsupportedFormatError as exc:
        sys.exit(str(exc))
    print(f"{file.name}: {len(docs)} document(s)")
    for doc in docs[:3]:
        print("-" * 60)
        print("metadata:", doc.metadata)
        print(doc.page_content[:500])
