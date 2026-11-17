"""文档一致性/覆盖判断（整理资料注意事项 26.10.26 剩余三项中的两项）。

1. 说明书参数一致性：说明书 PDF 里写的尺寸、重量要和表格/图片提取到的值对得上。
2. 认证覆盖判断：认证 PDF 里出现的型号，是否覆盖当前 SKU。

两者都优先走**文本**（确定、免费）；扫描件没有文本层时用视觉模型兜底，
并把结论标成「需人工确认」——不硬判。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# 尺寸：60*40*30cm / 60 x 40 x 30 cm / 23.6"x15.7"x11.8"
_DIM_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[*x×]\s*(\d+(?:\.\d+)?)\s*[*x×]\s*(\d+(?:\.\d+)?)\s*(mm|cm|m|inch|in|英寸|\")?",
    re.I,
)
# 重量：10kg / 22.05 lb / 500g
_W_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(kg|千克|公斤|g|克|lb|lbs|磅)", re.I)


def _pdf_text(path: str | Path) -> str:
    from .pdf_text import extract_pages

    got = extract_pages(path, max_pages=20)
    if got.get("error") or got.get("pages") is None:
        return ""
    return "\n".join(str(t or "") for t in (got.get("texts") or {}).values())


def _to_cm(value: float, unit: str) -> float:
    u = (unit or "cm").lower().replace('"', "inch")
    factor = {"mm": 0.1, "cm": 1.0, "m": 100.0, "inch": 2.54, "in": 2.54, "英寸": 2.54}.get(u, 1.0)
    return value * factor


def _to_kg(value: float, unit: str) -> float:
    u = (unit or "kg").lower()
    if u in {"g", "克"}:
        return value / 1000.0
    if u in {"lb", "lbs", "磅"}:
        return value * 0.45359237
    return value


def check_manual_consistency(
    manual_path: str | Path,
    expected_dimensions: tuple[float, float, float] | None = None,
    expected_weight_kg: float | None = None,
    *,
    tolerance: float = 0.05,
) -> dict[str, Any]:
    """说明书里的尺寸/重量是否和已提取值一致。

    expected_dimensions 用 cm；expected_weight_kg 用 kg。容差默认 5%。
    说明书里找不到对应数值时不判错，只标「说明书未写，无法核对」。
    """
    text = _pdf_text(manual_path)
    if not text:
        return {
            "rule": "manual_consistency",
            "label": "说明书参数核对",
            "status": "review",
            "severity": "review",
            "detail": "说明书没有可读文本（可能是扫描件），无法自动核对尺寸/重量，需人工确认。",
        }
    issues: list[str] = []
    checked = 0

    if expected_dimensions:
        found = []
        for m in _DIM_RE.finditer(text):
            dims = tuple(_to_cm(float(m.group(i)), m.group(4) or "cm") for i in (1, 2, 3))
            found.append(dims)
        if found:
            checked += 1
            exp_sorted = sorted(expected_dimensions)
            best = min(
                found,
                key=lambda d: sum(abs(a - b) / max(b, 1e-6) for a, b in zip(sorted(d), exp_sorted)),
            )
            diffs = [abs(a - b) / max(b, 1e-6) for a, b in zip(sorted(best), exp_sorted)]
            if max(diffs) > tolerance:
                issues.append(
                    "说明书尺寸 "
                    + "×".join(f"{v:.1f}" for v in best)
                    + "cm 与表格/图片的 "
                    + "×".join(f"{v:.1f}" for v in expected_dimensions)
                    + "cm 不一致"
                )
        else:
            issues.append("说明书里没找到尺寸数值，无法核对（建议向供应商要带参数的版本）")

    if expected_weight_kg:
        found_w = [
            _to_kg(float(m.group(1)), m.group(2)) for m in _W_RE.finditer(text)
        ]
        if found_w:
            checked += 1
            near = min(found_w, key=lambda w: abs(w - expected_weight_kg))
            if abs(near - expected_weight_kg) / max(expected_weight_kg, 1e-6) > tolerance:
                issues.append(
                    f"说明书重量 {near:.2f}kg 与已提取的 {expected_weight_kg:.2f}kg 不一致"
                )

    if issues:
        return {
            "rule": "manual_consistency",
            "label": "说明书参数与表格/图片不一致",
            "status": "fail" if checked else "review",
            "severity": "review",
            "detail": "；".join(issues),
        }
    return {
        "rule": "manual_consistency",
        "label": "说明书参数一致",
        "status": "pass",
        "severity": "review",
        "detail": f"已核对 {checked} 项（尺寸/重量），与说明书一致" if checked else "说明书未写参数，跳过核对",
    }


def check_cert_coverage(
    cert_path: str | Path,
    sku: str,
    *,
    sibling_skus: list[str] | None = None,
) -> dict[str, Any]:
    """认证是否覆盖该 SKU：看认证 PDF 里出现的型号。

    判定（从严）：
    - 文本里出现当前 SKU → 覆盖（pass）
    - 没出现当前 SKU，但出现同系列（前 2~4 位字母数字相同）→ review，需人工确认
    - 完全不含任何相关型号 → review，提示「认证未覆盖，需供应商补」
    - 扫描件无文本 → review，需人工看
    """
    text = _pdf_text(cert_path)
    if not text:
        return {
            "rule": "certification_coverage",
            "label": "认证覆盖待人工确认",
            "status": "review",
            "severity": "review",
            "detail": "认证文件没有可读文本（扫描件），需人工确认是否覆盖该 SKU。",
        }
    upper = text.upper()
    sku_u = str(sku or "").upper().strip()
    if sku_u and sku_u in upper:
        return {
            "rule": "certification_coverage",
            "label": "认证覆盖该 SKU",
            "status": "pass",
            "severity": "review",
            "detail": f"认证文件中出现型号 {sku_u}",
        }
    # 同系列：取 SKU 的前缀（字母+数字，去掉 -/空格）
    prefix = re.match(r"[A-Z0-9]{2,6}", re.sub(r"[^A-Z0-9]", "", sku_u))
    if prefix and prefix.group(0) in re.sub(r"[^A-Z0-9]", "", upper):
        return {
            "rule": "certification_coverage",
            "label": "认证可能覆盖（同系列）",
            "status": "review",
            "severity": "review",
            "detail": f"认证文件里出现同系列型号前缀 {prefix.group(0)}，但没直接出现 {sku_u}，需人工确认。",
        }
    others = [str(s).upper() for s in (sibling_skus or []) if s and str(s).upper() in upper]
    if others:
        return {
            "rule": "certification_coverage",
            "label": "认证覆盖的是同批其它 SKU",
            "status": "review",
            "severity": "review",
            "detail": f"认证文件覆盖 {('、'.join(others))}，未包含 {sku_u}，需确认是否适用。",
        }
    return {
        "rule": "certification_coverage",
        "label": "认证未覆盖该 SKU",
        "status": "review",
        "severity": "review",
        "detail": f"认证文件里没有找到 {sku_u} 或同系列型号，需供应商补充该型号的认证。",
    }

def _pdf_first_page_png(path: str | Path, dpi: int = 120) -> bytes | None:
    """把 PDF 第一页渲染成 PNG（给视觉模型看）。"""
    try:
        import fitz

        doc = fitz.open(str(path))
        if doc.page_count <= 0:
            return None
        pix = doc[0].get_pixmap(dpi=dpi)
        data = pix.tobytes("png")
        doc.close()
        return data
    except Exception:
        return None


CERT_AI_CACHE = "cert_ai_cache.json"


def _cert_hash(path: str | Path) -> str:
    import hashlib

    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()[:24]
    except OSError:
        return ""


def check_cert_coverage_ai_cached(
    cert_path: str | Path,
    sku: str,
    client: Any,
    reports_dir: Path,
    *,
    cache_only: bool = False,
) -> dict[str, Any]:
    """带缓存的 AI 认证覆盖判断：同一份证书 + 同一 SKU 只调一次模型。

    页面接口用 cache_only=True 秒回；真正的模型调用放后台 regen。
    """
    import json as _json

    key = f"{_cert_hash(cert_path)}|{str(sku or '').upper()}"
    cache_path = reports_dir / CERT_AI_CACHE
    try:
        cache = _json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    hit = cache.get(key)
    if hit:
        return hit
    if cache_only:
        return {
            "rule": "certification_coverage",
            "label": "认证覆盖检测中",
            "status": "review",
            "severity": "review",
            "detail": "AI 正在识别这份证书，稍后刷新即可看到结论。",
        }
    result = check_cert_coverage_ai(cert_path, sku, client)
    try:
        cache[key] = result
        cache_path.write_text(_json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    return result


def check_cert_coverage_ai(
    cert_path: str | Path,
    sku: str,
    client: Any,
    *,
    model: str = "hy-vision-2.0-instruct",
) -> dict[str, Any]:
    """用视觉模型读证书图片，判断是否覆盖该 SKU（扫描件也能判，不靠人工）。

    返回 status: pass（明确覆盖）/ review（需补或不确定）/ fail（明确不覆盖）
    """
    if client is None:
        return {
            "rule": "certification_coverage",
            "label": "认证覆盖待确认",
            "status": "review",
            "severity": "review",
            "detail": "视觉模型不可用，无法自动判断认证覆盖。",
        }
    png = _pdf_first_page_png(cert_path)
    if not png:
        return {
            "rule": "certification_coverage",
            "label": "认证覆盖待确认",
            "status": "review",
            "severity": "review",
            "detail": "证书文件无法渲染成图片（可能损坏），需重新向供应商要。",
        }
    import base64

    uri = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    prompt = (
        f"这是一份产品认证证书。请判断它是否覆盖型号「{sku}」。\n"
        "只回答三选一：\n"
        "1) 覆盖 —— 证书上明确出现了该型号\n"
        "2) 可能覆盖 —— 出现同系列型号但不完全一致\n"
        "3) 不覆盖 —— 没有相关型号\n"
        "第一行写结论，第二行用一句话说明证书上出现的型号。"
    )
    try:
        resp = client.chat(
            [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": uri}},
            ]}],
            max_tokens=2500, temperature=0.1,
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "rule": "certification_coverage",
            "label": "认证覆盖待确认",
            "status": "review",
            "severity": "review",
            "detail": f"调用视觉模型失败（{type(exc).__name__}），需人工看一眼。",
        }
    # 兼容推理模型（content 可能为空、答案在 reasoning_content）
    text = ""
    if isinstance(resp, dict):
        choices = resp.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            text = str(msg.get("content") or "").strip()
            if not text:
                text = str(msg.get("reasoning_content") or "").strip()
    else:
        text = str(resp or "")
    first = (text.splitlines() or [""])[0].strip()
    if "不覆盖" in text[:60] or "不覆盖" in first:
        status, label = "fail", "认证未覆盖该 SKU"
    elif "可能覆盖" in first or "可能" in first:
        status, label = "review", "认证可能覆盖（同系列）"
    elif "覆盖" in first:
        status, label = "pass", "认证覆盖该 SKU"
    else:
        status, label = "review", "认证覆盖待确认"
    return {
        "rule": "certification_coverage",
        "label": label,
        "status": status,
        "severity": "review",
        "detail": (text[:300] or f"模型未给出结论，建议补一份明确标注 {sku} 的证书"),
    }
