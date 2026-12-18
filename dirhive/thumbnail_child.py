# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 DirHive contributors
"""Make an image thumbnail in a limited child process.

``python -I -m dirhive.thumbnail_child FD SIZE MAX_PIXELS MEMORY_MB``: reads the image from
the open file descriptor FD, writes a WebP no larger than SIZE x SIZE to stdout.
"""

from __future__ import annotations

import io
import os
import sys
import warnings

from dirhive import limits

_FORMATS = ("JPEG", "MPO", "PNG", "GIF", "WEBP", "BMP", "DIB", "ICO", "TIFF", "AVIF")


def main() -> int:
    fd, size, max_pixels, memory_mb = (int(a) for a in sys.argv[1:5])
    limits.apply(memory_mb, 20)
    from PIL import Image, ImageOps  # imported only after the limits are in place

    Image.MAX_IMAGE_PIXELS = max_pixels
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    # Only ordinary picture formats: Pillow would otherwise guess from the contents, and some
    # formats (EPS, for one) hand the file to other programs.
    Image.init()
    allowed = [f for f in _FORMATS if f in Image.OPEN]
    with os.fdopen(fd, "rb", closefd=True) as source:
        image = Image.open(source, formats=allowed)
        if image.width * image.height > max_pixels:
            raise ValueError("image too large")
        image.draft("RGB", (size, size))  # JPEG: decode at a smaller scale, much faster
        image.seek(0)  # the first frame of animations
        image = ImageOps.exif_transpose(image)
        image.thumbnail((size, size), Image.Resampling.LANCZOS, reducing_gap=3.0)
        alpha = image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info)
        image = image.convert("RGBA" if alpha else "RGB")
        out = io.BytesIO()
        image.save(out, "WEBP", quality=78, method=4)
    sys.stdout.buffer.write(out.getvalue())
    return 0


if __name__ == "__main__":
    sys.exit(main())
