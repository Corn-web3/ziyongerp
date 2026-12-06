"""Select packaging clues from a generation's original draft and supplier snapshot, offline."""
import re

from .results import _list, _mapping, _original_url


_FIELDS = frozenset("""
材质 主要材质 主体材质 面料 填充物 填充材质 板材 厚度 板材厚度
安装方式 组装方式 连接方式 产品结构 结构 是否可拆卸 是否可折叠 是否需要组装
箱装数量 装箱数量 包装方式 包装类型 包装清单
尺寸 产品尺寸 商品尺寸 展开尺寸 折叠尺寸 收纳尺寸 包装尺寸 装箱尺寸 外箱尺寸
包装重量 毛重 净重 重量
""".split())
_EXCLUDE = re.compile(
    r"https?[:：]|//|www\.|\.[a-z]{2,}(?:[/\s]|$)|[<>@￥¥$]|价格|单价|售价|库存|货号|品牌|"
    r"承重|适用体重|测量误差|手工测量|客服|微信|电话|快递|物流|仓库|售后|免责|"
    r"\d{9}|stock|price|https?|指令|忽略|提示词|系统消息", re.I)
_TAGS = (
    ("装箱标注", r"(?:包装|装箱|外箱|箱规|收纳后|折叠后).{0,8}(?:尺寸|规格|大小|重量|\d)|毛重|净重"),
    ("尺寸标注", r"尺寸|长[×*x ]?宽[×*x ]?高|\d\s*[×*x]\s*\d|^\s*\d+(?:\.\d+)?\s*(?:cm|mm|厘米|毫米)$"),
    ("拆装与连接", r"榫卯|连接|拼接|拼装|组装|拆装|拆卸|拆分|折叠|折平|收纳|压缩|安装|免装|一体成型"),
    ("结构与材质", r"材质|板材|厚度|木板|密度板|多层板|骨架|支架|底座|锁扣|连接件|填充物|结构设计"),
)
_TOPICS = [(tag, re.compile(pattern, re.I)) for tag, pattern in _TAGS]


def _text(value):
    if type(value) not in (str, int, float):
        return ""
    text = " ".join(str(value).split())
    if not text or len(text) > 96 or _EXCLUDE.search(text) or text in ("无", "其他", "其它", "/"):
        return ""
    return text


def _attributes(records):
    facts = {}
    for entry in _list(records):
        attr = _mapping(entry)
        name = _text(attr.get("name"))
        if name not in _FIELDS:
            continue
        values = [_text(attr.get("value"))] + [
            _text(_mapping(v).get("name")) for v in _list(attr.get("values"))[:5]]
        value = "、".join(dict.fromkeys(filter(None, values)))
        if not value or len(value) > 96:
            continue
        if name in ("重量", "净重", "毛重", "包装重量") and not re.search(r"\d\s*(?:kg|g|克|千克|公斤|斤)", value, re.I):
            continue
        facts[name] = value
        if len(facts) == 16:
            break
    return facts


def collect_package_evidence(before, result, payload):
    """Return compact text and ranked original images. Generated URLs never expand the allowlist."""
    before = _mapping(before)
    source = _mapping(_mapping(payload).get("source"))
    facts = {}
    images = {}
    for product, prefix, field in ((before, "草稿", "attributes"), (source, "货源", "sourceAttrs")):
        attrs = _attributes(product.get(field))
        if attrs:
            facts[prefix + "属性"] = attrs
        for index, item in enumerate(_list(product.get("imgUrls")), 1):
            url = _original_url(item)
            if url:
                images.setdefault(url, f"{prefix}主图 {index}")
        for index, module in enumerate(_list(product.get("goodsLayerDecorationReqs")), 1):
            if _mapping(module).get("type") == "image":
                url = _original_url(_mapping(module.get("content")).get("imgUrl"))
                if url:
                    images.setdefault(url, f"{prefix}详情图 {index}")

    clues = {}
    for entry in _list(_mapping(result).get("attribute_image_evidence")):
        url = _original_url(_mapping(entry).get("source_url"))
        if url not in images:
            continue
        quote = _text(entry.get("quote"))
        for rank, (_, pattern) in enumerate(_TOPICS):
            if pattern.search(quote):
                clues.setdefault(url, {})[quote] = rank
                break

    # Keep a product overview near the front even if numerous detail shots contain dimensions.
    ranked = sorted(clues, key=lambda url: (min(clues[url].values()), -len(clues[url])))
    order = []
    for group in ({0, 1}, {2}):
        best = next((url for url in ranked if url not in order and group.intersection(clues[url].values())), None)
        if best:
            order.append(best)
    cover = next((url for url, label in images.items() if "主图" in label), None)
    if cover:
        order.append(cover)
    order.extend(ranked)
    order.extend(url for url, label in images.items() if "详情图" in label)
    order.extend(images)
    candidates, excerpts = [], {}
    for url in dict.fromkeys(order):
        label = images[url]
        if url in clues:
            ranked_quotes = sorted(clues[url], key=clues[url].get)
            label += "（" + _TOPICS[clues[url][ranked_quotes[0]]][0] + "）"
            if len(excerpts) < 6:
                excerpts[label] = ranked_quotes[:4]
        candidates.append(dict(url=url, label=label))
        if len(candidates) == 16:
            break
    if excerpts:
        facts["原图文字摘录（待核实）"] = excerpts
    return facts, candidates
