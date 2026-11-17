"""Extract attributed labels and cell values from bounded local attachments."""
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import hashlib
import re
import zipfile


# Cap materialized data; large bundles can still expose bounded members.
MAX_MEMBER = 8*1024*1024
MAX_BUNDLE = 180*1024*1024


def _xlsx(stream, label):
    from openpyxl import load_workbook
    book=load_workbook(stream, read_only=True, data_only=True, keep_links=False)
    out=[]; warnings=[]
    try:
        if len(book.worksheets)>16:warnings.append("工作表数量超过核验范围")
        for sheet in book.worksheets[:16]:
            if (sheet.max_row or 0)>800 or (sheet.max_column or 0)>100:
                warnings.append("工作表行列超出核验范围")
            header=[]; sku_index=None
            for i,row in enumerate(sheet.iter_rows(max_col=100,max_row=min(sheet.max_row or 800,800),values_only=True),1):
                cells=[str(c).strip() if c is not None else "" for c in row]
                filled=[(j,c) for j,c in enumerate(cells) if c]
                if not filled:continue
                sku_col=next((j for j,c in filled if re.fullmatch(r"(?:产品|商品|供应商|厂家)?\s*SKU(?:号|编号|型号)?|产品型号|产品货号",c,re.I)),None)
                if sku_col is not None:
                    header=cells;sku_index=sku_col;continue
                if header and sku_index is not None:
                    sku=cells[sku_index].strip()
                    if not sku or len(sku)>80 or sku.startswith("="):continue
                    out.append((f"{label} / {sheet.title} R{i}","sku",sku,sku))
                    for j,v in filled:
                        if j!=sku_index and header[j] and len(v)<=240 and not v.startswith("="):
                            out.append((f"{label} / {sheet.title} R{i}C{j+1}",header[j],v,sku))
                elif len(filled)==2 and len(filled[0][1])<=24 and len(filled[1][1])<=240:
                    out.append((f"{label} / {sheet.title} R{i}",filled[0][1],filled[1][1],""))
    finally:
        book.close()
    return out,warnings


def _extract(stream, name, depth=0, budget=None, min_pixels=1000):
    budget=[48*1024*1024] if budget is None else budget
    ext=Path(name).suffix.lower()
    if ext in (".xlsx",".xlsm",".et") and zipfile.is_zipfile(stream):
        with zipfile.ZipFile(stream) as checked:
            if sum(row.file_size for row in checked.infolist())>96*1024*1024:
                raise ValueError("表格展开后过大，尚未核验")
        stream.seek(0)
        return _xlsx(stream,name)
    if ext==".zip" and depth<2:
        facts=[];warnings=[]
        with zipfile.ZipFile(stream) as z:
            members=[e for e in z.infolist() if not e.is_dir() and "__MACOSX" not in e.filename]
            if len(members)>220:warnings.append("文件较多，部分成员尚未核验")
            for member in members[:220]:
                suffix=Path(member.filename).suffix.lower()
                if suffix not in {".xlsx",".xlsm",".xls",".et",".pdf",".jpg",".jpeg",".png",".webp",".txt",".md",".docx",".rar",".zip"}:continue
                if member.file_size>min(MAX_MEMBER,budget[0]) or member.flag_bits&1:
                    warnings.append("部分成员加密或超过本地解析限额");continue
                budget[0]-=member.file_size
                member_name=member.filename
                if not(member.flag_bits&0x800):
                    try:member_name=member_name.encode("cp437").decode("gbk")
                    except (UnicodeEncodeError,UnicodeDecodeError):pass
                try:
                    facts2,w=_extract(BytesIO(z.read(member)),name+" / "+member_name,depth+1,budget,min_pixels)
                    facts.extend(facts2);warnings.extend(w)
                except Exception:
                    warnings.append("部分附件未能解析")
        return facts,warnings
    if ext in (".jpg",".jpeg",".png",".webp"):
        from PIL import Image
        with Image.open(stream) as im:
            w,h=im.size
            if w*h>32_000_000:return [],["图片过大，尚未核验"]
            # A diagram or lifestyle photo is not the required white-background product image.
            is_diagram=bool(re.search(r"尺寸图|规格图|dimension|drawing",name,re.I))
            if not is_diagram and not re.search(r"白底|主图|white[-_ ]?background|main[-_ ]?(image|photo)",name,re.I):
                return [],["图片用途未注明，不能自动确认是否为白底图或尺寸图"]
            shrink=im.convert("RGBA");shrink.thumbnail((60,60))
            white_bg=Image.new("RGBA",shrink.size,"white")
            white_bg.alpha_composite(shrink); pixels=white_bg.convert("RGB")
            rim=[pixels.getpixel((x,y)) for x in range(pixels.width) for y in range(pixels.height)
                 if x in (0,pixels.width-1) or y in (0,pixels.height-1)]
            white=sum(min(pixel)>=240 for pixel in rim)/max(1,len(rim))
            # Require foreground variation so a completely blank image isn't accepted.
            foreground=any(min(pixels.getpixel((x,y)))<220 for x in range(pixels.width) for y in range(pixels.height))
        key="image_diagram" if is_diagram else "image_white"
        defects=[]
        if ext not in (".jpg",".jpeg") or im.format!="JPEG": defects.append("需要 JPG 格式")
        if w!=h: defects.append("比例须为 1:1")
        if min(w,h)<=min_pixels: defects.append(f"宽高均须大于 {min_pixels} 像素")
        if not foreground: defects.append("画面缺少可辨主体")
        if not is_diagram and white<.9: defects.append("边缘未达到白底要求")
        value=f"{w}×{h}；"+("、".join(defects) if defects else "符合")
        return [(name,key,value,"")],[]
    if ext==".pdf" and re.search(r"说明书|manual|instruction",name,re.I):
        from pypdf import PdfReader
        reader=PdfReader(stream)
        if reader.is_encrypted or len(reader.pages)>100:return [],["说明书内容未能完整核验"]
        texts=[page.extract_text() or "" for page in reader.pages]
        if any(len(re.findall(r"[\u4e00-\u9fff]",t))>=8 for t in texts):value="包含中文页"
        elif texts and all(re.search(r"[A-Za-z]{3}",t) for t in texts):value="可读取英文说明书"
        else:value="说明书语言待核验"
        return [(name,"manual",value,"")],[]
    if ext==".docx":
        from xml.etree import ElementTree
        with zipfile.ZipFile(stream) as z:
            info=z.getinfo("word/document.xml")
            if info.file_size>MAX_MEMBER:return [],["文档过大，尚未核验"]
            xml=ElementTree.fromstring(z.read(info))
            word="{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            lines=["".join(n.text or "" for n in p.iter(word+"t")) for p in xml.iter(word+"p")]
        truncated=len(lines)>1500 or any(len(l)>1000 for l in lines)
        return [(name+" / 段"+str(i),"text",l[:1000],"") for i,l in enumerate(lines[:1500],1) if l],["文档部分段落超出核验范围"] if truncated else []
    if ext in (".txt",".md"):
        raw=stream.read(256*1024+1)
        try:s=raw.decode("utf-8-sig")
        except UnicodeDecodeError:s=raw.decode("gb18030",errors="replace")
        lines=s.splitlines()
        truncated=len(raw)>256*1024 or len(lines)>1500 or any(len(l)>1000 for l in lines)
        return [(name+" / 行"+str(i),"text",line[:1000],"") for i,line in enumerate(lines[:1500],1) if line.strip()],["文档超出核验范围"] if truncated else []
    if ext in (".xls",".et",".rar",".7z",".zip"):return [],["该附件格式尚未完成内容核验"]
    return [],[]


@lru_cache(maxsize=160)
def read_file(path, name, size, mtime_ns, ctime_ns, min_pixels=1000):
    if size>MAX_BUNDLE:
        return [],["文件大小超出本地核验限额"],"oversize"
    try:
        with Path(path).open("rb") as stream:
            # Fingerprint the bytes as well as the item metadata.
            sha=hashlib.file_digest(stream,"sha256").hexdigest();stream.seek(0)
            facts,warnings=_extract(stream,name,min_pixels=min_pixels)
            return facts,list(dict.fromkeys(warnings)),sha
    except Exception as exc:
        return [],["附件暂未读出（"+type(exc).__name__+"）"],"could-not-read"
