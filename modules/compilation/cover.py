# -*- coding: utf-8 -*-
"""封面尺寸校验（规范第4节）：横版 4:3 1600x1200，竖版 3:4 1200x1600。

正式 AI 封面由外部生成后替换，这里只校验，不生成、不拉伸、不裁切。
"""

from __future__ import annotations

COVER_SIZES = {
    "horizontal": (1600, 1200),
    "vertical": (1200, 1600),
}


class CoverSizeError(ValueError):
    pass


def validate_cover_size(width: int, height: int, orientation: str) -> bool:
    if orientation not in COVER_SIZES:
        raise ValueError(f"未知封面方向: {orientation}（应为 horizontal/vertical）")
    expected = COVER_SIZES[orientation]
    if (int(width), int(height)) != expected:
        raise CoverSizeError(
            f"{orientation} 封面尺寸应为 {expected[0]}x{expected[1]}，"
            f"实际 {width}x{height}；请按比例重新生成，不要拉伸/裁切旧图"
        )
    return True


def validate_cover_file(path: str, orientation: str) -> bool:
    from PIL import Image

    with Image.open(path) as img:
        return validate_cover_size(img.width, img.height, orientation)
