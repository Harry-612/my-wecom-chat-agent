"""Derive the batch's current questions and report from attributable local evidence."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import re
from pathlib import Path
import math

from .batch_evidence_files import read_file
from .batch_evidence_sources import DECL, _tag, collect


@dataclass(frozen=True)
class Rule:
    label: str
    pattern: str
    request: str
    per_sku: bool = True


RULES = {
    "dimensions": Rule("产品尺寸", r"产品(?:长宽高|尺寸)|商品尺寸|裸品尺寸|product dimensions?", "提供产品长、宽、高及单位"),
    "package_dimensions": Rule("包装尺寸", r"包装(?:长宽高|尺寸)|箱规|外箱尺寸|package dimensions?", "提供包装长、宽、高及单位"),
    "net_weight": Rule("净重", r"净重|net weight", "提供产品净重及单位"),
    "gross_weight": Rule("毛重", r"毛重|gross weight", "提供含包装毛重及单位"),
    "stock": Rule("库存", r"现货(?:数量)?|库存(?:数量)?|stock|inventory", "提供当前可供库存数量"),
    "price_ddp": Rule("自提 DDP 价格", r"\bDDP\b|自提价", "提供自提 DDP 美元报价"),
    "ddp_fees": Rule("DDP 费用范围", r"(?:DDP|自提价).{0,12}(?:全包|含|费用|费)|(?:含|不含)全部费用", "确认自提 DDP 报价是否包含全部费用", False),
    "dropship_price": Rule("一件代发价格", r"一件代发(?:价|报价|价格)?|代发价|dropship", "提供一件代发美元报价"),
    "color": Rule("可供颜色", r"(?:可供)?颜色|colou?r", "确认可供颜色"),
    "packaging": Rule("包装语言", r"包装语言|包装(?:上|为|为全|是|有|无|不含|含|没有|采用|全部|全)|(?:英文|中文)包装", "确认包装是否含中文", False),
    "carrier_ups": Rule("UPS", r"\bUPS\b", "确认自提能否指定 UPS", False),
    "carrier_fedex": Rule("FedEx", r"Fed\s?Ex|联邦快递", "确认自提能否指定 FedEx", False),
    "manual": Rule("英文说明书", r"说明书|使用手册|user manual|instruction manual", "补充可核验的英文说明书"),
    "image_white": Rule("白底图", r"白底(?:图|照|主图)|白色背景图|white background", "提供 JPG 白底图，1:1 且宽高均大于 1000 像素"),
    "image_diagram": Rule("尺寸图", r"尺寸图|规格图|dimension drawing", "提供 JPG 尺寸图，1:1 且宽高均大于 1000 像素"),
    "product_link": Rule("产品链接", r"商品链接|产品链接|产品网址|product (?:link|url)", "提供对应产品链接"),
    "restrictions": Rule("平台使用限制", r"平台.{0,4}(?:使用)?限制|平台上架|(?:亚马逊|Amazon|Walmart).{0,5}(?:限制|上架)|(?:不能|禁止|仅限|不允许).{0,8}(?:亚马逊|Amazon|平台)", "确认是否有上架平台或素材使用限制", False),
}
UNKNOWN = re.compile(r"不清楚|待确认|不确定|大概|可能|估计|待核实|未知|待定|没有确认|差不多|暂不清楚",re.I)
ASKING = re.compile(r"请(?:问|提供|确认|问下|补)|麻烦|能否|是否|有没有|多少|[?？]|吗(?:[，。！!]|$)")
PROMISE = re.compile(r"(?:明天|稍后|过会|晚点|之后|周[一二三四五六日]|今天晚些).{0,9}(?:给|发|补|提供)|(?:会|稍后|之后)补(?:上|发|充)")
UNAVAILABLE = re.compile(r"(?:无法|没法|不能|不方便|暂时不能)提供|(?:没有|暂无|无)(?:可用的?)?(?:英文)?(?:说明书|白底图|尺寸图|产品链接)|(?:说明书|白底图|尺寸图|产品链接)[：: ]*(?:没有|暂无|无)[。！! ]*$")
NUMBER = r"(?<![\w.])-?\d+(?:\.\d+)?"
UNIT_LEN = r"(?<![A-Za-z])(?:mm|cm|in(?:ches)?|ft|m|毫米|厘米|英寸|英尺|米)(?![A-Za-z])"
UNIT_WT = r"(?<![A-Za-z])(?:kg|lbs?|oz|g|千克|公斤|克|磅|盎司)(?![A-Za-z])"
SOURCE_KINDS = {"assignment":"开发资料整理群","supplier_chat":"供应商群","developer_file":"开发批次附件","supplier_file":"供应商群附件"}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _match(key, text):
    return re.search(RULES[key].pattern, text, re.I)


def _classify(key, value, *, verified_file=False):
    """Return status, concise evidenced value, and the specific finding."""
    v = value.strip(" \t:：-")
    if UNKNOWN.search(v):
        return "ambiguous", "", "当前答复未给出确定结论"
    if PROMISE.search(v):
        return "promised", "", "供应商已承诺后续补充"
    if UNAVAILABLE.search(v):
        return "unavailable", "", "供应商已明确无法提供"
    if key in ("image_diagram", "image_white", "manual"):
        if verified_file:
            if v.endswith("；符合"):
                return "review", v.split("；")[0], "文件已收到，比例、像素和格式初核通过；图内文字、产品或尺寸标注待内部核验"
            if v=="可读取英文说明书":
                return "review",v,"文件已收到，英文文本可读取，说明书适用 SKU 待内部核验"
            if "待核验" in v:
                return "review", "", v
            return "noncompliant", "", v
        return "review", "", "已有相关答复，待内部核对对应文件内容"
    if key in ("dimensions","package_dimensions","net_weight","gross_weight"):
        dimension = key.endswith("dimensions")
        unit = re.search(UNIT_LEN if dimension else UNIT_WT, v, re.I)
        nums = re.findall(r"(?<![\d.])-?\d+(?:\.\d+)?", v)
        if len(nums) != (3 if dimension else 1) or not unit:
            return "ambiguous", "", "数值、完整规格或单位尚不明确"
        if any(float(x)<=0 for x in nums):
            return "noncompliant", "", "数值必须为正"
        return "confirmed", "×".join(nums)+" "+unit[0], ""
    if key=="stock":
        count=re.fullmatch(r"(?:当前|现有|有|为|约|可售|剩余|现货|数量|库存|[:：=\s])*?(-?\d+)(?:\.0+)?\s*(?:件|个|台|套|pcs)?[。 ]*",v,re.I)
        if count:
            n=int(count[1])
            return ("confirmed",str(n),"") if n>=0 else ("noncompliant","","库存数量不能小于零")
        if re.fullmatch(r"(?:已)?(?:无货|缺货|无库存|售罄)[。 ]*",v):
            return "confirmed", "0", ""
        return "ambiguous","","尚无确切的当前可供数量"
    if key in ("price_ddp","dropship_price"):
        price = re.search(r"(?:US\$|USD|美元|\$)\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:USD|美元|美金)",v,re.I)
        if not price:
            return "ambiguous","","未同时确认美元币种和金额"
        amount=price[1] or price[2]
        return ("confirmed",amount+" USD","") if float(amount)>0 else ("noncompliant","","报价应大于零")
    if key=="ddp_fees":
        if re.search(r"不含|未含|另收|额外收",v):
            return "noncompliant","","报价另有未含费用"
        if re.search(r"全包|全含|(?:含|包括)(?:有)?(?:全部|所有|一切)费用",v):return "confirmed","包含全部费用",""
    if key=="packaging":
        if re.search(r"无中文|没有中文|不含中文|无汉字|纯英文|全英文|英文包装|包装(?:为|是)英文",v):
            return "confirmed","英文或不含中文",""
        if re.search(r"有中文|含中文|中文包装|中英文",v):
            return "noncompliant","","包装含中文，需确认可行的遮盖方案"
    if key.startswith("carrier_"):
        if re.search(r"不能|不可|不支持|不可以|无法|不行|不能指定",v):return "confirmed","不支持指定",""
        if re.search(r"可以|支持|可指定|均可|都可|没问题|可用|能指定",v):return "confirmed","支持指定",""
    if key=="color":
        color=v.strip("：:。 ")
        if re.fullmatch(r"[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z、/,， 空\-]{0,45}",color) and re.search(r"黑|白|灰|蓝|红|绿|金|银|米|棕|紫|黄|粉|橙|木色|透明|原色|black|white|blue|gray|grey|red|brown|green|yellow|pink|purple|beige|silver|gold|oak|natural",color,re.I):
            return "confirmed",color,""
    if key=="product_link":
        link=re.search(r"https?://[A-Za-z0-9][^\s，。；;<>]+",v)
        if link:return "confirmed",link[0],""
    if key=="restrictions":
        if re.search(r"无限制|没有限制|无平台限制|不限平台",v):return "confirmed","无限制",""
        if re.search(r"禁止|不可|不能|仅限|不允许",v):
            site=re.search(r"亚马逊|Amazon|沃尔玛|Walmart|Wayfair|eBay|Temu",v,re.I)
            if site:
                return "confirmed",("仅限" if "仅限" in v else "限制使用")+site[0],""
    return "ambiguous","","已提及此项，具体条件尚不明确"


def _segments(text):
    # Keep commas inside a value or a list of SKUs. Split at a comma when a new labeled field begins.
    for line in re.split(r"[\n；;。]+",text):
        for seg in re.split(r"[,，]\s*(?=(?:[\u4e00-\u9fffA-Za-z ]{1,16}[:：]|Fed\s?Ex|UPS|DDP|一件代发|产品尺寸|包装尺寸|包装(?:为|有|无)|净重|毛重|库存))",line,flags=re.I):
            if seg.strip():yield seg.strip()


def _facts(text, header="", verified=False):
    labeled=header+"："+text if header else text
    if ASKING.search(text) and not header:return
    for key,rule in RULES.items():
        if verified and header in RULES:
            if key==header:yield key,_classify(key,text,verified_file=True)
            continue
        match=_match(key,header or text)
        if not match:continue
        if header:
            value=text
            if key in ("dimensions","package_dimensions","net_weight","gross_weight"):
                units=re.findall(UNIT_LEN if key.endswith("dimensions") else UNIT_WT,header,re.I)
                if units and not re.search(UNIT_LEN if key.endswith("dimensions") else UNIT_WT,value,re.I):value+=" "+units[-1]
            if key in ("price_ddp","dropship_price") and re.search(r"\busd\b|美元|\$",header,re.I):value+=" USD"
        else:
            value=text[match.end():].lstrip("：: =")
        if key in ("packaging","carrier_ups","carrier_fedex","ddp_fees","restrictions"):
            value=labeled
        if PROMISE.search(labeled) or UNAVAILABLE.search(labeled) or UNKNOWN.search(labeled):
            value=labeled
        yield key,_classify(key,value)


def _ref(item, locator=""):
    return item["kind"]+":"+str(item["seq"])+(":"+_digest(locator)[:12] if locator else "")

def _file_fields(name, warning=""):
    if "图片" in warning or Path(name).suffix.lower() in {".jpg",".jpeg",".webp",".png"} or name=="未下载图片":
        return {"image_white","image_diagram"}
    if re.search(r"说明书|manual|instruction",name,re.I):
        return {"manual"}
    return set(RULES)

def _document_scope(locator):
    # Row/cell and paragraph locators share a parent worksheet or member document.
    return re.sub(r" / (?:R\d+(?:C\d+)?|[行段]\d+)$","",locator)

def _foreign_documents(values,bid,code):
    excluded=set()
    family=None
    if code and bid.startswith(code) and bid[len(code):].isdigit():
        family=re.compile(r"(?<![A-Za-z0-9])"+re.escape(code)+r"\d{"+str(len(bid)-len(code))+r"}(?![A-Za-z0-9])",re.I)
    for locator,header,value,_ in values:
        doc=_document_scope(locator)
        declared={m.upper() for m in DECL.findall(header+"："+value)}
        if header=="text":declared.update(m.upper() for m in DECL.findall(value))
        if family:declared.update(m.upper() for m in family.findall(doc))
        if declared-{bid}:excluded.add(doc)
    return excluded


def _measure(value):
    nums=[float(v) for v in re.findall(r"\d+(?:\.\d+)?",value)]
    unit=value.split()[-1].lower().strip()
    scales={"m":100,"米":100,"cm":1,"厘米":1,"mm":0.1,"毫米":0.1,"in":2.54,"inches":2.54,"英寸":2.54,"ft":30.48,"英尺":30.48,
            "kg":1,"千克":1,"公斤":1,"g":0.001,"克":0.001,"lb":.45359237,"lbs":.45359237,"磅":.45359237,"oz":.028349523,"盎司":.028349523}
    return [n*scales[unit] for n in nums] if unit in scales else []

def _pick(candidates,key=""):
    if not candidates:return "missing","","已核对范围内尚未找到",[]
    newest=max(c[0] for c in candidates)
    choices=[c for c in candidates if c[0]==newest]
    outcomes={(c[1],c[2],c[3]) for c in choices}
    refs=list(dict.fromkeys(c[4] for c in choices))
    if len(outcomes)>1:return "ambiguous","","同期来源的内容不一致",refs
    status,value,detail=next(iter(outcomes))
    if key in ("dimensions","package_dimensions","net_weight","gross_weight") and status=="confirmed" and not any(c[5] for c in choices):
        # Compare the latest measurement from each independent source channel.
        # Revisions within one channel replace its own older measurements.
        channel={}
        for c in sorted(candidates,key=lambda c:c[0]):
            if c[1]=="confirmed":channel[c[4].split(":",1)[0]]=c
        current=_measure(value)
        for c in channel.values():
            other=_measure(c[2])
            if len(current)==len(other) and any(not math.isclose(a,b,rel_tol=.005,abs_tol=.001) for a,b in zip(current,other)):
                return "ambiguous","","资料与群内规格不一致，请确认正确值",list(dict.fromkeys(refs+[c[4]]))
    return status,value,detail,refs


def build_batch_evidence(settings,store,batch_id):
    bid=str(batch_id or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{1,63}",bid):
        raise ValueError("批次编号格式无效")
    meta, messages, files=collect(settings,store,bid)
    saved=meta.pop("_selection",{})
    try:sop_text=Path(settings.sop_path).read_text("utf-8-sig")
    except (AttributeError,OSError):sop_text=""
    threshold=re.search(r"(?:大于|超过|>)\s*(\d{2,5})\s*[x×X*]\s*\1(?!\d)",sop_text)
    min_pixels=int(threshold[1]) if threshold else 1000
    refs={}
    raw=[]
    versions=[("sop",_digest(sop_text))]
    limitations=list(meta["limitations"])
    coverage_gaps=defaultdict(list)
    sheet_skus={s.casefold():s for s in meta["skus"]}
    manifests=[]
    latest_manifest_time=0
    def reference(item,locator=""):
        ref=_ref(item,locator)
        if ref not in refs:
            label=SOURCE_KINDS[item["kind"]]+" #"+str(item["seq"])
            if locator:label+=" · "+locator
            refs[ref]={"id":ref,"kind":item["kind"],"label":label,"seq":item["seq"],"msgtime":int(item["time"]*1000)}
        return ref

    previous=None
    for m in messages:
        if m["kind"]=="context_question":
            previous=m
            continue
        ref=reference(m)
        versions.append((ref,m["time"],_digest(m["text"])))
        if m["kind"]=="supplier_chat" and previous and 0<=m["time"]-previous["time"]<=900:
            keys=[k for k in RULES if _match(k,previous["text"])]
            if len(keys)==1 and keys[0].startswith("carrier_") and re.fullmatch(r"(可以|支持|不能|不支持|不行|没问题)[。！! ]*",m["text"].strip()):
                raw.append((m,ref,RULES[keys[0]].label,m["text"],"",False,previous["text"]))
        previous=None
        for line in _segments(m["text"]):
            raw.append((m,ref,"",line,"",False,line))
    for f in files:
        ref=reference(f, f["name"])
        path=f["path"]
        primary=(f["kind"]=="developer_file" and Path(f["name"]).suffix.lower() in {".xlsx",".xlsm",".et"} and
                 not re.search(r"配件|备件|零件|accessor|spare|parts",f["name"],re.I))
        if primary:latest_manifest_time=max(latest_manifest_time,f["time"])
        if not path:
            for key in _file_fields(f["name"]):coverage_gaps[key].append(ref)
            limitations.append("已记录附件但本机暂无可读文件："+refs[ref]["label"])
            versions.append((ref,"unavailable"))
            continue
        try:
            stat=path.stat()
            values,warnings,sha=read_file(str(path),f["name"],stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns,min_pixels)
        except OSError:
            values,warnings,sha=[],["附件暂不可读"],"unavailable"
        versions.append((ref,sha))
        for warning in warnings:
            limitations.append(refs[ref]["label"]+"："+warning)
            for key in _file_fields(f["name"],warning):coverage_gaps[key].append(ref)
        file_skus={}
        foreign=_foreign_documents(values,bid,meta["supplier_code"])
        if foreign:
            limitations.append(refs[ref]["label"]+" 中另有其他批次资料，已排除对应文档或工作表")
        for locator,header,v,sku in values:
            if _document_scope(locator) in foreign:continue
            if header=="sku":
                file_skus.setdefault(v.casefold(),v)
                continue
            raw.append((f,reference(f,locator),"" if header=="text" else header,v,sku,header in RULES,locator))
        if file_skus and primary:
            sku_hash=_digest(sorted(file_skus))
            candidate={"fingerprint":_digest([bid,ref,sha,sku_hash]),"source_sha256":sha,"source_seq":f["seq"],"source_ref":ref,
                       "sku_set_sha256":sku_hash,"skus":sorted(file_skus.values()),"sku_count":len(file_skus)}
            manifests.append((f["time"],file_skus,ref,bool(warnings or foreign),candidate))
    sku_count=None
    sku_conflict=False
    skus=sheet_skus
    current=[m for m in manifests if m[0]==latest_manifest_time]
    candidates=[m[4] for m in current if not m[3]]
    selected=next((c for c in candidates if c["fingerprint"]==saved.get("fingerprint")),None)
    selection={"state":"none","source_ref":"","fingerprint":"","sku_count":None,"note":""}
    if saved:
        selection={"state":"confirmed" if selected else "stale","source_ref":selected["source_ref"] if selected else "",
                   "fingerprint":saved["fingerprint"],"sku_count":selected["sku_count"] if selected else None,
                   "note":saved.get("note",""),"selected_at":saved.get("selected_at","")}
    if selected:
        skus={sku.casefold():sku for sku in selected["skus"]}
        sku_count=len(skus)
        if sheet_skus and set(skus)!=set(sheet_skus):
            limitations.append("已按人工确认的开发清单核定本批 SKU；六表历史口径不同，其额外行不纳入本批")
    elif saved:
        sku_conflict=True
        skus=current[0][1] if current else {}
        limitations.append("此前核定的开发清单已变更或当前不可核验，需重新确认后才能汇报 SKU 数量")
    elif current:
        main=current[0][1]
        skus=main
        sku_conflict=(any(set(m[1])!=set(main) or m[3] for m in current)
                      or bool(sheet_skus and set(main)!=set(sheet_skus)))
        if sku_conflict:
            limitations.append(f"开发批次清单（{len(main)} 个不同 SKU）与登记资料或其他清单的口径待核对，暂不汇报 SKU 数量")
        else:sku_count=len(main)
    elif skus:
        limitations.append("当前只有登记表中的 SKU，尚无可独立核对的本批开发清单，暂不汇报 SKU 数量")
    scalar=defaultdict(list)
    metadata=defaultdict(list)
    for item,ref,header,value,sku,verified,context in raw:
        if len(value)>1100:continue
        if sku and sku.casefold() not in skus:continue
        label_value=header+"："+value if header else value
        if not ASKING.search(label_value):
            for key,p in (("category",r"(?:产品)?(?:品类|类目|category)\s*[:：]\s*([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z &/-]{0,29})(?=$|[，。;；、\n])"),
                          ("distribution",r"([一二12]部?分销)"),
                          ("payment_terms",r"(?:账期|结算方式)\s*[:：为是 ]*\s*(月结\s*\d{1,3}\s*天|月结|周结|现结|货到付款|\d{1,3}\s*天)"),
                          ("supplier_code",r"供应商(?:编号|编码|缩写)?\s*[:：]\s*([A-Za-z][A-Za-z0-9_-]{1,24})(?![A-Za-z0-9_-])")):
                match=re.search(p,label_value,re.I)
                if match and not UNKNOWN.search(label_value):metadata[key].append((item["time"],"confirmed",match[1].strip(),"",ref))
        for key,(status,val,detail) in _facts(value,header,verified):
            targets={skus[sku.casefold()]} if sku and sku.casefold() in skus else {s for s in skus.values() if _tag(context,s)}
            if selected and not targets and any(_tag(context,s) for s in sheet_skus.values() if s.casefold() not in skus):
                continue
            if not RULES[key].per_sku:targets={""}
            elif not targets:
                if len(skus)<=1:targets=set(skus.values()) or {""}
                elif re.search(r"全批|所有(?:款|商品|产品|SKU)|全部(?:都|款|SKU)|各款均",context,re.I):
                    targets=set(skus.values())
                else:
                    targets={"<unscoped>"}
                    if key in ("image_white","image_diagram","manual") and status=="review":
                        detail+="，来源也未注明适用 SKU"
                    else:
                        status,val,detail="ambiguous","","来源未注明适用 SKU"
            for target in targets:
                corrected=bool(re.search(r"更正|纠正|修正|更新为|以(?:这|此|现).{0,12}为准",value))
                scalar[key,target].append((item["time"],status,val,detail,ref,corrected))
    report_refs={}
    registry_ref="batch_registry"
    refs[registry_ref]={"id":registry_ref,"kind":"registry","label":"本批次登记与已确认的供应商资料","seq":None}
    meta["payment_terms"]=""
    for key in ("supplier_code","category","distribution","payment_terms"):
        status,val,detail,ids=_pick(metadata[key])
        if meta[key]:
            report_refs[key]=[registry_ref]
        if not meta[key] and status=="confirmed":
            meta[key]=val
            report_refs[key]=ids
        elif status=="confirmed" and meta[key] and val.casefold()!=str(meta[key]).casefold():
            limitations.append("登记与最新资料中的"+{"supplier_code":"供应商编号","distribution":"分销类型","category":"品类"}[key]+"不一致，待核对")
            if key=="supplier_code":
                meta["supplier_name"]=""
            meta[key]=""
    fields=[]; groups=defaultdict(list)
    # If a retained file is missing or unparsed it may already contain the answer.
    # Keep that uncertainty in the workbench instead of asking the supplier to resubmit.
    identifiable_sources=any(v["kind"] in ("developer_file","assignment") for v in refs.values())
    can_ask_missing=bool(identifiable_sources and meta["roomid"] and not any("归属" in warning for warning in limitations))
    review_refs=[r for r,v in refs.items() if v["kind"] in ("assignment","supplier_chat")][:4]
    for key,rule in RULES.items():
        scope=sorted(skus.values()) if rule.per_sku and skus else [""]
        for sku in scope:
            status,val,detail,ids=_pick(scalar[key,sku] or scalar[key,"<unscoped>"],key)
            if status=="missing" and coverage_gaps[key]:
                detail="已收到的附件尚未完整核验，暂缓对外追问"
            field={"key":key,"sku":sku,"label":rule.label,"status":status,"value":val,"detail":detail,"source_refs":ids or coverage_gaps[key][:4] or review_refs}
            fields.append(field)
            if meta["roomid"] and not (sku_conflict and sku) and (status in ("ambiguous","noncompliant") or (status=="missing" and can_ask_missing and not coverage_gaps[key])):
                groups[key,status,detail].append(field)
    questions=[]
    for (key,status,detail),items in groups.items():
        scope=[f["sku"] for f in items if f["sku"]]
        prefix=("、".join(scope)+"：") if scope else ""
        request=RULES[key].request.replace("1000",str(min_pixels)) if key.startswith("image_") else RULES[key].request
        if detail=="来源未注明适用 SKU":
            request="请标明已提供的"+RULES[key].label+"分别适用于哪些 SKU"
        elif status in ("ambiguous","noncompliant"):
            request=RULES[key].label+"："+detail+"，请"+request
        q=prefix+request+"。"
        questions.append({"key":key+"."+status+"."+_digest(detail)[:8],"field_key":key,"status":status,"skus":scope,"question":q,
                          "source_refs":list(dict.fromkeys(r for f in items for r in f["source_refs"]))})
    question_text="\n".join(q["question"] for q in questions)
    facts=[("批次编号",bid),("供应商编号",meta["supplier_code"]),("供应商名称",meta["supplier_name"]),
           ("分销类型",meta["distribution"]),("品类",meta["category"]),("SKU 数量",str(sku_count) if sku_count else "")]
    report=[k+"："+v for k,v in facts if v]
    notes=[]
    for f in fields:
        if f["status"]=="unavailable" or (f["key"]=="packaging" and f["status"]=="noncompliant") or (f["key"]=="restrictions" and f["status"]=="confirmed" and f["value"]!="无限制") or (f["key"].startswith("carrier_") and f["value"]=="不支持指定"):
            notes.append((f["sku"]+" " if f["sku"] else "")+f["label"]+"："+(f["value"] or f["detail"]))
    if notes:report.append("备注："+"；".join(notes))
    if meta["archive_path"]:report.append("归档路径："+meta["archive_path"])
    developer_facts=[*facts,("账期",meta["payment_terms"])]
    developer="本批资料核对\n"+"\n".join(k+"："+v for k,v in developer_facts if v)
    gaps=[k for k,v in developer_facts if not v]
    if gaps:developer+="\n请补充或核实"+"、".join(gaps)+"。"
    else:developer+="\n请核对以上批次信息。"
    zero_skus=sorted({f["sku"] for f in fields if not sku_conflict and f["sku"] and f["key"]=="stock" and f["status"]=="confirmed" and f["value"]=="0"})
    if sku_count:report_refs["sku_count"]=[selected["source_ref"]] if selected else [m[2] for m in current]
    if meta["archive_path"]:
        refs["batch_archive"]={"id":"batch_archive","kind":"registry","label":"本批次已上传归档记录","seq":None}
        report_refs["archive_path"]=["batch_archive"]
    report_refs.update({"batch_id":[registry_ref],"supplier_name":[registry_ref] if meta["supplier_name"] else []})
    return {**{k:v for k,v in meta.items() if k not in ("skus","limitations")},"skus":sorted(skus.values()),"sku_count":sku_count,"zero_stock_skus":zero_skus,"report_source_refs":report_refs,
            "developer_roster_candidates":candidates,"developer_roster_candidate":candidates[0] if len(candidates)==1 else None,
            "developer_roster_selection":selection,"roster_conflict":sku_conflict,
            "fields":fields,"questions":questions,"question_text":question_text,"developer_template":developer,
            "finish_report":"\n".join(report),"limitations":list(dict.fromkeys(limitations)),"sources":list(refs.values()),
            "fingerprint":_digest([meta,versions,fields,questions,developer,report,selection])}


def confirm_developer_roster(settings,store,batch_id,fingerprint,note=""):
    evidence=build_batch_evidence(settings,store,batch_id)
    candidate=next((c for c in evidence["developer_roster_candidates"] if c["fingerprint"]==fingerprint),None)
    if not candidate:
        raise ValueError("开发清单版本已变更或无法完整核验，请刷新后核对")
    store.save_developer_roster_selection(evidence["batch_id"],candidate,note)
    result=build_batch_evidence(settings,store,evidence["batch_id"])
    if result["developer_roster_selection"]["state"]!="confirmed":
        raise ValueError("开发清单刚刚更新，请重新核对")
    return result
