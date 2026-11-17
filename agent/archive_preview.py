"""统一压缩包预览适配层：zip / tar 系（gz/bz2/xz）/ 7z / rar。

对外只有两个能力：
- list_entries(source) -> [{name, size}]     列包内文件清单（按大小降序）
- read_entry(source, entry) -> bytes          读包内单个文件

source 可以是路径字符串或文件对象（BytesIO），嵌套压缩包直接把 read_entry
的返回包成 BytesIO 传回来即可。
依赖：zip/tar 为标准库；7z 需 py7zr；rar 需 rarfile + 系统后端（unar/7z）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


def _suffixes(name: str) -> list[str]:
    return [s.lower() for s in Path(name).suffixes]


def _kind(name: str) -> str:
    """按文件名判断压缩类型。"""
    sufs = _suffixes(name)
    joined = "".join(sufs[-2:])
    if joined in (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tbz2") or sufs[-1:] == [".tar"]:
        return "tar"
    last = sufs[-1] if sufs else ""
    if last == ".zip":
        return "zip"
    if last == ".7z":
        return "7z"
    if last == ".rar":
        return "rar"
    return ""


def _open(source: Any):
    """路径字符串转二进制文件对象；文件对象原样返回。"""
    if isinstance(source, (str, Path)):
        return open(source, 'rb')
    return source


def list_entries(source: Any) -> list[dict[str, Any]]:
    fh = _open(source)
    kind = _kind(getattr(fh, "name", "") or str(source))
    out: list[dict[str, Any]] = []
    if kind == "zip":
        import zipfile

        with zipfile.ZipFile(fh) as zf:
            for zi in zf.infolist():
                if zi.is_dir():
                    continue
                # 跳过 Mac/Windows 的压缩垃圾（__MACOSX、._xxx、.DS_Store、Thumbs.db）
                if is_archive_junk(zi.filename):
                    continue
                fixed = _zip_entry_name(zi)
                if is_archive_junk(fixed):
                    continue
                out.append({
                    "name": fixed,
                    "size": zi.file_size,
                    # entry 用原始名（zipfile.read 要原始名），前端展示用 name
                    "entry_path": zi.filename,
                })
    elif kind == "tar":
        import tarfile

        with tarfile.open(fileobj=fh, mode="r:*") as tf:
            for m in tf.getmembers():
                if m.isfile() and not is_archive_junk(m.name):
                    out.append({"name": m.name, "size": m.size})
    elif kind == "7z":
        import py7zr

        with py7zr.SevenZipFile(fh, "r") as z:
            for e in z.list():
                if not e.is_directory and not is_archive_junk(e.filename):
                    out.append({"name": e.filename, "size": e.uncompressed or 0})
    elif kind == "rar":
        import rarfile

        with rarfile.RarFile(fh) as rf:
            for i in rf.infolist():
                if not i.is_dir():
                    out.append({"name": i.filename, "size": i.file_size})
    else:
        raise ValueError("不支持的压缩格式（支持 zip/tar.gz/tar.bz2/tar.xz/tar/7z/rar）")
    return sorted(out, key=lambda x: -x["size"])


MAC_JUNK_PREFIXES = ("__MACOSX/", "__MACOSX\\", "._", ".DS_Store", "Thumbs.db", "__MACOSX")


def is_archive_junk(name: str) -> bool:
    """判断是不是压缩包里的系统垃圾文件。

    Mac 打 zip 会塞 `__MACOSX/` 目录和 `._xxx` 资源分支文件（每个只有几百字节，
    不是真文件）；Windows 会塞 Thumbs.db。这些不该出现在预览清单里——
    用户点了会看到「破图」，以为是系统坏了。
    """
    low = str(name or "").replace("\\", "/").lower()
    if low.startswith("__macosx/"):
        return True
    base = low.rsplit("/", 1)[-1]
    if base.startswith("._") or base in (".ds_store", "thumbs.db", "desktop.ini"):
        return True
    return False


def _zip_entry_name(info: Any) -> str:
    """解出 zip 内文件的真实名字。

    Windows 打的包文件名常常是 GBK 且没设 UTF-8 标志位，zipfile 按 cp437 解码
    就成了「WUpro Cinema ½èöº...」这种乱码，前端拿这个乱码当 entry 传回来，
    后端自然找不到文件（图片变成破图）。这里按 GBK/GB18030/BIG5 回正。
    """
    raw_name = getattr(info, "filename", "") or ""
    try:
        bits = int(getattr(info, "flag_bits", 0) or 0)
    except Exception:
        bits = 0
    if bits & 0x800:          # 明确标了 UTF-8
        return raw_name
    if not raw_name:
        return raw_name
    try:
        raw_bytes = raw_name.encode("cp437")
    except Exception:
        return raw_name
    # 顺序很重要：UTF-8 优先（很多包是「UTF-8 字节 + 没标标志位」，
    # 被 zipfile 按 cp437 解成 µèòσ╜▒ 这种），再退 GBK 系。
    for enc in ("utf-8", "gbk", "gb18030", "big5", "shift_jis"):
        try:
            decoded = raw_bytes.decode(enc)
            # 解出来还带控制字符就当失败
            if decoded and not any(ord(ch) < 32 for ch in decoded):
                return decoded
        except Exception:
            continue
    return raw_name


def _norm_name(s: str) -> str:
    """压缩包内文件名的规范化：忽略大小写、全半角、乘号写法、空格差异。

    踩过的坑：包内实际是「G1 1920x1080/Slice 15.png」，
    前端传的是「G1 1920×1080/Slice 15.png」（× 是 U+00D7），
    zipfile.read 要求严格相等 → 抛 "There is no item named ..."。
    """
    out = str(s or "").replace("×", "x").replace("✕", "x").replace("＊", "*")
    out = out.replace("（", "(").replace("）", ")").replace("／", "/")
    return out.replace(" ", "").lower()


def _resolve_name(names: list[str], want: str) -> str | None:
    if not want:
        return None
    if want in names:
        return want
    low = want.lower()
    for n in names:
        if n.lower() == low:
            return n
    nw = _norm_name(want)
    for n in names:
        if _norm_name(n) == nw:
            return n
    base = want.replace("\\", "/").split("/")[-1].lower()
    for n in names:
        if n.replace("\\", "/").split("/")[-1].lower() == base:
            return n
    return None


def read_entry(source: Any, entry: str) -> bytes:
    fh = _open(source)
    kind = _kind(getattr(fh, "name", "") or str(source))
    source = fh
    if kind == "zip":
        import zipfile

        with zipfile.ZipFile(fh) as zf:
            infos = zf.infolist()
            # 匹配键用「解码后的名字」：清单展示的是解码名（如 G1 1920×1080/Slice 6.png），
            # 而实际条目名可能是 cp437 乱码（G1 1920├ù1080/...），直接拿乱码列表匹配必失败。
            decoded_map: dict[str, str] = {}
            raw_names: list[str] = []
            for zi in infos:
                raw_names.append(zi.filename)
                decoded_map[_zip_entry_name(zi)] = zi.filename
            found = _resolve_name(list(decoded_map.keys()), entry)
            if not found:
                found = _resolve_name(raw_names, entry)
            if not found:
                raise KeyError(f"包内找不到 {entry}（共 {len(raw_names)} 个文件）")
            return zf.read(decoded_map.get(found, found))
    if kind == "tar":
        import tarfile

        with tarfile.open(fileobj=fh, mode="r:*") as tf:
            _names = tf.getnames()
            _found = _resolve_name(_names, entry)
            member = tf.getmember(_found or entry)
            fh = tf.extractfile(member)
            if fh is None:
                raise ValueError(f"包内 {entry} 不是常规文件")
            return fh.read()
    if kind == "7z":
        import py7zr

        import os as _os
        import tempfile as _tempfile

        with py7zr.SevenZipFile(fh, "r") as z:
            with _tempfile.TemporaryDirectory() as td:
                z.extract(path=td, targets=[entry])
                cand = _os.path.join(td, entry)
                if _os.path.exists(cand):
                    with open(cand, "rb") as ef:
                        return ef.read()
                raise ValueError(f"包内未找到 {entry}")
    if kind == "rar":
        import rarfile

        with rarfile.RarFile(fh) as rf:
            return rf.read(entry)
    raise ValueError("不支持的压缩格式")
