"""Shop/category PDF bindings and evidence for Miaoshou's manual requirement."""
import json
import re
from urllib.parse import urlsplit


_DEFAULT_CAT_TREE_GUIDE = {
    "name": "猫爬架.PDF", "override": True,
    "url": ("https://earth-rt.chengji-inc.com/app_attach_file/15235074/pddkj/2026-11-18/"
            "391543b6-b261-44fa-a1bc-307c7677a708.pdf"),
}

# Existing installation default. An explicit empty binding disables it for that shop.
CATEGORY_GUIDES = {
    "1497": _DEFAULT_CAT_TREE_GUIDE,
    "1735": {**_DEFAULT_CAT_TREE_GUIDE, "override": False},
    "12407": {**_DEFAULT_CAT_TREE_GUIDE, "override": False},
    "12503": {**_DEFAULT_CAT_TREE_GUIDE, "override": False},
}

# Verified leaf names from the Temu shop category tree. Supplier labels can differ.
CATEGORY_NAMES = {"1497": "猫爬架", "12407": "床头柜", "12503": "其他（沙发床）", "1735": "狗自动喂食器"}


def validate_setting(body):
    if not isinstance(body, dict) or set(body) - {"shop_id", "cid", "category", "name", "url", "marked", "override", "remove"}:
        raise ValueError("说明书设置参数有误。")
    shop, cid = (str(body.get(k, "")) for k in ("shop_id", "cid"))
    if not all(re.fullmatch(r"[1-9][0-9]{0,99}", v) for v in (shop, cid)):
        raise ValueError("请填写有效的店铺 ID 和末级类目 ID。")
    if body.get("remove") is True and len(body) == 3:
        return shop, cid, {}
    if "remove" in body or any(type(body.get(k, False)) is not bool for k in ("marked", "override")):
        raise ValueError("说明书设置选项有误。")
    setting = {k: body.get(k, False) for k in ("marked", "override")}
    for key, limit in (("category", 200), ("name", 200), ("url", 2048)):
        v = body.get(key, "")
        if not isinstance(v, str) or len(v.strip()) > limit or re.search(r"[\x00-\x1f\x7f\ud800-\udfff]", v):
            raise ValueError("类目名称、文件名或链接过长，或包含无效字符。")
        setting[key] = v.strip()
    name, url = setting["name"], setting["url"]
    if not name and not url and setting["marked"] and not setting["override"]:
        return shop, cid, setting
    if not re.fullmatch(r"[^/\\]+\.pdf", name, re.I):
        raise ValueError("请填写以 .pdf 结尾的说明书文件名，最多 200 字。")
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.hostname and parsed.username is None
                 and parsed.port != 0 and not re.search(r"[\s\\]", url) and parsed.path.lower().endswith(".pdf"))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("请填写已上传的 HTTPS 说明书链接，文件路径须以 .pdf 结尾。")
    return shop, cid, setting


def guide_rejection(message):
    return message.startswith("妙手拒绝回传") and bool(re.search(r"该类目(?:需要|必须|需)上传(?:商品|产品)?说明书", message))


def platform_flag(rules):
    # Most versions omit this flag. An absent field is not evidence of an exemption.
    for key in ("requiredProductGuide", "requiredProductGuideFile", "productGuideRequired"):
        if type(rules.get(key)) is bool:
            return rules[key]
    return None


def binding(cid, row=None):
    user = json.loads(row["settings_json"]) if row and row["settings_json"] is not None else CATEGORY_GUIDES.get(cid, {})
    return dict(name="", url="", marked=False, override=False, category="") | user | {
        "rejected": bool(row and row["rejected"]),
        "platform": bool(row["platform"]) if row and row["platform"] is not None else None,
    }


def guide_info(shop, cid, config, draft, *, shop_name="", category="", flag=None):
    if flag is None:
        flag = config.get("platform")
    rejected = config.get("rejected") and flag is None
    enforced = bool(flag is True or rejected)
    required = True if enforced or config.get("marked") else flag
    if flag is True:
        reason = "妙手类目规则要求上传说明书。"
    elif rejected:
        reason = "妙手曾因该店铺的此类目缺少说明书而拒绝回传。"
    elif config.get("marked"):
        reason = "已在本店铺标记为必填。"
    elif flag is False:
        reason = "妙手类目规则显示说明书非必填。"
    else:
        reason = "妙手未提供必填标记，保存时仍可能要求说明书。"

    def field(key):
        value = draft.get(key)
        return value.strip() if isinstance(value, str) else ""

    draft_url, draft_name = field("productGuideFileUrl"), field("productGuideFileName")
    use_config = bool(config["url"] and (config["override"] or not draft_url))
    source = "configured" if use_config else "draft" if draft_url else "missing"
    return dict(shop_id=shop, shop_name=shop_name or shop, cid=cid,
                category=category or config["category"] or CATEGORY_NAMES.get(cid, ""),
                required=required, enforced=enforced, reason=reason,
                name=config["name"], url=config["url"], marked=config["marked"], override=config["override"],
                draft_name=draft_name, draft_url=draft_url, source=source,
                file_name=config["name"] if use_config else draft_name,
                missing=required is True and source == "missing")


def missing_message(cid):
    return f"类目 {cid} 必须上传说明书。请配置适用的 PDF，或在妙手草稿上传后重新检查。"
