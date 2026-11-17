"""图片规格化处理（整理资料注意事项 26.10.26 的「执行」）。

用户明确（2026-11-13）：
- **不是补白**，而是要像图片编辑里「裁剪」那样，在原图基础上裁成 1:1；
- 只对**实物图**（产品实拍）执行；
- **Excel 截图、表格截图这类不处理**（裁了反而把表格切坏）。

做法：
1. 先判断是不是「该处理的实物图」——文件名像截图/表格、或宽高比极端的，跳过；
2. 找产品主体（非白区域）的边界框，以它为中心裁一个正方形，避免产品不在正中时被切掉；
3. 裁完最小边不足 1000 的，等比放大到 1000；
4. 统一存白底 JPEG。
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

# 放大目标 1024：用户规则是「宽高都 >1000」，放大到正好 1000 不满足严格大于，
# 会被自己的达标判断判回 fail（踩过）——1024 稳妥越过 1000。
MIN_SIDE = 1024
JPEG_QUALITY = 95

# 明显是截图/表格/文档的，不裁剪（裁了会把内容切坏）
SKIP_NAME_HINTS = (
    "截图", "截屏", "屏幕快照", "screenshot", "screen shot", "screen_shot",
    "表格", "台账", "清单", "excel", "xlsx", "文档", "参数表", "报价单",
)
# 宽高比超过这个值，基本是长截图/网页长图，不裁
SKIP_RATIO = 3.0


def is_photo_candidate(name: str, width: int, height: int) -> tuple[bool, str]:
    """判断这张图该不该按实物图裁剪。返回 (是否处理, 原因)。"""
    low = str(name or "").lower()
    for hint in SKIP_NAME_HINTS:
        if hint in low:
            return False, f"文件名像截图/表格（含「{hint}」），不裁剪"
    if not width or not height:
        return False, "取不到尺寸"
    ratio = max(width, height) / float(min(width, height))
    if ratio > SKIP_RATIO:
        return False, f"宽高比 {ratio:.1f} 太极端（像长截图），不裁剪"
    return True, "实物图，按 1:1 裁剪"


def looks_like_table_or_screenshot(img: Any) -> tuple[bool, str]:
    """按画面特征判断是不是「表格截图 / 参数表截图」——这类图不能裁不能放大（会丢信息）。

    用户 2026-11-16：Excel 表格截图不需要 1:1、不需要 >1000px，只有产品实物图 /
    尺寸图 / 白底图才守这些规则。文件名常不带「截图」字样（如 HT04Black-40.jpg），
    所以必须看画面本身。
    判据（确定性统计，numpy 向量化，单张 <50ms）：
      1) 近白像素占比 > 35%
      2) 存在「横贯 70% 宽」的长直线 ≥2 条 **且**「竖贯 70% 高」的长直线 ≥2 条
         （表格是网格；产品图往往只有竖直边，横线为 0）
    """
    try:
        import numpy as np
        from PIL import Image

        small = img.convert("RGB")
        # NEAREST 保留原像素：双三次会把 1px 细线冲淡到识别不出来（踩过）
        small.thumbnail((400, 400), Image.NEAREST)
        arr = np.asarray(small, dtype=np.int16)
        if arr.size == 0:
            return False, ""
        h, w = arr.shape[:2]
        if w < 20 or h < 20:
            return False, ""
        # 亮度 <235 视为「非白」（表格线/文字/产品）
        gray = (arr[:, :, 0] * 299 + arr[:, :, 1] * 587 + arr[:, :, 2] * 114) // 1000
        dark = gray < 235
        white_ratio = 1.0 - float(dark.mean())

        def _longest_run(mask_1d: Any) -> int:
            """一维布尔序列里最长连续 True 的长度（向量化差分 + 累加）。"""
            if not mask_1d.any():
                return 0
            idx = np.flatnonzero(np.diff(np.concatenate(([0], mask_1d.view(np.int8), [0]))))
            if idx.size < 2:
                return int(mask_1d.sum())
            return int((idx[1::2] - idx[::2]).max())

        long_rows = sum(1 for y in range(h) if dark[y].sum() >= w * 0.7 and _longest_run(dark[y]) > w * 0.7)
        long_cols = sum(1 for x in range(w) if dark[:, x].sum() >= h * 0.7 and _longest_run(dark[:, x]) > h * 0.7)

        if white_ratio > 0.35 and long_rows >= 2 and long_cols >= 2:
            return True, (f"画面像表格/参数表截图（白底 {white_ratio:.0%}、"
                          f"横贯长线 {long_rows} 条、竖贯长线 {long_cols} 条），不裁剪不放大")
    except Exception:
        pass
    return False, ""


def _product_center(img: Any) -> tuple[float, float]:
    """找产品主体（非白区域）的中心；找不到就退回画面中心。"""
    try:
        gray = img.convert("L")
        # 亮度 <245 视为非白（产品/阴影）
        mask = gray.point(lambda p: 255 if p < 245 else 0)
        bbox = mask.getbbox()
        if bbox:
            left, upper, right, lower = bbox
            # bbox 贴边（等于整图）说明背景不是白的，退回中心
            if (right - left) < img.width * 0.98 or (lower - upper) < img.height * 0.98:
                return (left + right) / 2.0, (upper + lower) / 2.0
    except Exception:
        pass
    return img.width / 2.0, img.height / 2.0


def normalize_product_image(
    data: bytes,
    *,
    name: str = "",
    force: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """把实物图处理成「1:1 + 最小边 ≥1000 + jpg」。

    - 不是 1:1 → **居中/按产品裁成正方形**（不是补白）
    - 最小边 < 1000 → 等比放大
    - 截图/表格类 → 原样返回，不处理
    """
    try:
        from PIL import Image
    except Exception:
        return data, {"ok": False, "reason": "未安装 Pillow"}

    try:
        img = Image.open(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        return data, {"ok": False, "reason": f"图片打不开（{type(exc).__name__}）"}

    original = f"{img.width}×{img.height}"
    changes: list[str] = []

    if not force:
        should, why = is_photo_candidate(name, img.width, img.height)
        if not should:
            return data, {"ok": True, "skipped": True, "reason": why,
                          "original": original, "final": original, "changes": [why]}
        # 文件名没线索时，再看画面本身：表格/参数表截图不裁不放大（会丢信息）
        _is_tbl, _tbl_why = looks_like_table_or_screenshot(img)
        if _is_tbl:
            return data, {"ok": True, "skipped": True, "reason": _tbl_why,
                          "original": original, "final": original, "changes": [_tbl_why]}

    # 转白底 RGB
    if img.mode in ("RGBA", "LA", "P"):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        img = bg
        changes.append("透明底转白底")
    elif img.mode != "RGB":
        img = img.convert("RGB")

    # 裁成 1:1（以产品主体为中心，取短边为边长）
    if img.width != img.height:
        side = min(img.width, img.height)
        cx, cy = _product_center(img)
        left = int(max(0, min(cx - side / 2.0, img.width - side)))
        top = int(max(0, min(cy - side / 2.0, img.height - side)))
        before = f"{img.width}×{img.height}"
        img = img.crop((left, top, left + side, top + side))
        changes.append(f"裁剪 {before} → {img.width}×{img.height}")

    # 最小边不足 1000 → 等比放大
    if min(img.width, img.height) < MIN_SIDE:
        scale = MIN_SIDE / float(min(img.width, img.height))
        new_size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
        img = img.resize(new_size, Image.LANCZOS)
        changes.append(f"放大到 {new_size[0]}×{new_size[1]}")

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return out.getvalue(), {
        "ok": True,
        "original": original,
        "final": f"{img.width}×{img.height}",
        "changes": changes or ["已合规，未改动"],
        "bytes_before": len(data),
        "bytes_after": len(out.getvalue()),
    }


def normalize_file(src: str | Path, dst: str | Path | None = None) -> tuple[bytes, dict[str, Any]]:
    raw = Path(src).read_bytes()
    data, info = normalize_product_image(raw, name=Path(src).name)
    if dst and info.get("ok") and not info.get("skipped"):
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(data)
        info["saved_to"] = str(dst)
    return data, info
