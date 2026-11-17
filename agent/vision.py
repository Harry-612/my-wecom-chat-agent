"""Turn a local image into a data URI the multimodal model can read.

Images from supplier chats are phone screenshots: large and often rotated.
They are downscaled before encoding so one request stays a few hundred KB
instead of several megabytes.
"""

from __future__ import annotations

import base64
import io
from pathlib import Path

DEFAULT_MAX_SIDE = 1280
DEFAULT_QUALITY = 85


def image_data_uri(path: str | Path, max_side: int = DEFAULT_MAX_SIDE, quality: int = DEFAULT_QUALITY) -> str:
    """Return ``data:image/jpeg;base64,...`` for the given image file.

    HEIC/PDF and other non-image formats raise ValueError: they need a
    different pipeline and must not be silently treated as images.
    """
    source = Path(path)
    if not source.exists():
        raise FileNotFoundError(str(source))
    from PIL import Image

    with Image.open(source) as image:
        image = image.convert("RGB")
        width, height = image.size
        longest = max(width, height)
        if longest > max_side:
            ratio = max_side / float(longest)
            image = image.resize((max(1, int(width * ratio)), max(1, int(height * ratio))), Image.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality, optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return "data:image/jpeg;base64," + encoded


def describe_prompt(text: str) -> list[dict]:
    """Build a user message that carries one image plus a question."""
    return [{"role": "user", "content": text}]
