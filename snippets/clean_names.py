"""Turn messy filenames into predictable ones."""

import re
from pathlib import Path

KEEP = re.compile(r"[^a-z0-9]+")
EXTRA = {"jpeg": "jpg", "tif": "tiff"}


def clean(name: str) -> str:
    path = Path(name)
    stem = KEEP.sub("-", path.stem.lower()).strip("-")
    suffix = path.suffix.lower().lstrip(".")
    suffix = EXTRA.get(suffix, suffix)
    return f"{stem or 'file'}.{suffix}" if suffix else stem or "file"


if __name__ == "__main__":
    samples = [
        "Screenshot 2026-01-04 at 11.22.31.PNG",
        "My File (final) v2.jpeg",
        "__weird__name__.TXT",
    ]
    for sample in samples:
        print(f"{sample!r:44} -> {clean(sample)}")
