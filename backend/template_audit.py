"""Compare current drafts with an account-local index. Only manual checks contact Miaoshou."""
from collections import defaultdict

from .miaoshou import MiaoshouError, MiaoshouGlobalError, _id


def empty_index():
    return dict(drafts={}, templates={}, required={}, paths={}, names={}, errors={}, checked_at=None)


def _compact_templates(entries):
    if entries == []:
        return []
    templates = []
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("sizeTemplateSource") in ("erp", "api"):
            try:
                tid = _id(entry.get("sizeTemplateId"), "模板")
            except MiaoshouError:
                continue
            templates.append(dict(id=tid, source=entry["sizeTemplateSource"], name=entry.get("name") or ""))
    if not templates:
        raise MiaoshouError("妙手返回的尺码模板列表格式异常。")
    return templates


def remember_product(index, shop, draft, detail, rules):
    """Reuse evidence already obtained for a generation or a draft preview."""
    try:
        cid = _id(detail.get("cid"), "类目")
    except MiaoshouError:
        return
    key = f"{shop}:{draft}"
    index["drafts"][key] = cid
    index["errors"].pop("draft:" + key, None)
    name = detail.get("category_name") or detail.get("categoryName") or detail.get("category")
    if isinstance(name, str) and name.strip():
        index["names"][cid] = name.strip()
    path = detail.get("category_path")
    if isinstance(path, (list, tuple)) and path and all(isinstance(p, str) and p.strip() for p in path):
        index["paths"][cid] = path
    if type(rules.get("requiredSizeTemplate")) is bool:
        index["required"][f"{shop}:{cid}"] = rules["requiredSizeTemplate"]
        index["errors"].pop(f"rule:{shop}:{cid}", None)
    selected = rules.get("sizeChartTemplate") or {}
    if isinstance(selected, dict) and selected.get("choices"):
        # Several compatible options prove that the category has templates.
        # Do not turn any one of them into an automatic preference.
        try:
            entries = _compact_templates(selected["choices"])
        except MiaoshouError:
            return
        if entries:
            index["templates"][cid] = entries
            index["errors"].pop("templates:" + cid, None)
        return
    if isinstance(selected, dict) and selected.get("catalogEmpty") is True:
        # The client sets this flag only for an explicit empty list. An unavailable
        # selection alone can also mean invalid data, transport failure or ambiguity.
        index["templates"][cid] = []
        index["errors"].pop("templates:" + cid, None)
        return
    if isinstance(selected, dict) and selected.get("status") == "selected":
        try:
            template, = _compact_templates([selected])
        except MiaoshouError:
            return
        known = index["templates"].setdefault(cid, [])
        for entry in known:
            if entry["id"] == template["id"] and entry["source"] == template["source"]:
                if template["name"]:
                    entry["name"] = template["name"]
                break
        else:
            known.append(template)
        index["errors"].pop("templates:" + cid, None)


def _category_paths(nodes, wanted, parents=()):
    for node in nodes.values():
        if not isinstance(node, dict):
            continue
        name = node.get("nameChinese") or node.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        path = (*parents, name.strip())
        cid = str(node.get("cid"))
        if cid in wanted:
            yield cid, path
        children = node.get("children")
        if isinstance(children, dict):
            yield from _category_paths(children, wanted, path)


def category_path(catalog, cid):
    """Resolve the full picker path for a newly detected gap only."""
    try:
        return next((path for _, path in _category_paths(catalog.category_tree(), {cid})), ())
    except MiaoshouError:
        # The operator can still choose the category in the editor.
        return ()


def _read_missing_rules(catalog, cid, shops, required, errors):
    for shop in shops:
        key = f"{shop}:{cid}"
        error = "rule:" + key
        if key in required and error not in errors:
            continue
        try:
            needed = catalog.category_rules(shop, cid).get("requiredSizeTemplate")
            if type(needed) is not bool:
                raise MiaoshouError("妙手未明确该类目是否需要尺码模板。")
            required[key] = needed
            errors.pop(error, None)
        except MiaoshouError as exc:
            errors[error] = str(exc)
            if isinstance(exc, MiaoshouGlobalError):
                raise


def audit_templates(catalog, products, *, index=None, refresh_all=False, refresh_categories=False, progress=None):
    """With no catalog this is a local comparison, including for new, unclassified drafts."""
    if index is None:
        index = empty_index()
    drafts, templates, required, paths, errors = (index[k] for k in ("drafts", "templates", "required", "paths", "errors"))
    current = {(p["shop_id"], p["draft_id"]): p for p in products if p.get("listed", True)}
    # A full refresh can stop halfway through a quota window. Remember its
    # unfinished drafts, including whether their categories still need reading.
    refresh = index.setdefault("refresh", {})
    if refresh_all:
        refresh.update({f"{shop}:{draft}": refresh_categories for shop, draft in current})
    categories = defaultdict(lambda: defaultdict(list))
    names, issues, missing = index["names"], [], {}
    pending = 0

    for checked, ((shop, draft), product) in enumerate(current.items(), 1):
        row = {k: product.get(k, "") for k in ("shop_id", "shop_name", "draft_id", "title", "image_url")}
        key = f"{shop}:{draft}"
        error_key = "draft:" + key
        detail = product
        cid = product.get("cid") or drafts.get(key)
        if catalog is not None:
            try:
                if refresh.get(key) or not cid or error_key in errors:
                    detail = catalog.detail(shop, draft)
                    cid = detail.get("cid")
                cid = drafts[key] = _id(cid, "类目")
                if key in refresh:
                    refresh[key] = False
                errors.pop(error_key, None)
            except MiaoshouError as exc:
                errors[error_key] = str(exc)
                if isinstance(exc, MiaoshouGlobalError):
                    raise
        if error_key in errors:
            issues.append(dict(cid="", category_name="", category_path="", products=[row], message=errors[error_key]))
        elif not cid or refresh.get(key):
            pending += 1
        else:
            cid = str(cid)
            name = detail.get("category_name") or detail.get("categoryName") or detail.get("category")
            if isinstance(name, str) and name.strip():
                names[cid] = name.strip()
            categories[cid][shop].append(row)
        if progress:
            progress(checked, len(current), 0, 0)

    # Query once per distinct category. A known template covers all shops, so no
    # shop rule is needed unless Miaoshou confirms an empty template list.
    for checked, (cid, shops) in enumerate(categories.items(), 1):
        lookup = "templates:" + cid
        unfinished = [f"{shop}:{row['draft_id']}" for shop, rows in shops.items() for row in rows
                      if f"{shop}:{row['draft_id']}" in refresh]
        if catalog is None and unfinished and lookup not in errors:
            pending += sum(map(len, shops.values()))
            continue
        # For a cached empty list with no confirmed gap, recover missing rules
        # first. Only a mandatory shop needs a fresh check for new templates.
        unknown = cid not in templates and any(required.get(f"{s}:{cid}") is not False for s in shops)
        read_list = bool(unfinished or lookup in errors or unknown)
        rules_checked = False
        if catalog is not None and not read_list and templates.get(cid) == []:
            def mandatory(shop):
                return required.get(f"{shop}:{cid}") is True and f"rule:{shop}:{cid}" not in errors

            if not any(map(mandatory, shops)):
                _read_missing_rules(catalog, cid, shops, required, errors)
                rules_checked = True
            read_list = any(map(mandatory, shops))
        if catalog is not None and read_list:
            try:
                data = catalog.size_templates(cid)
                templates[cid] = _compact_templates(data.get("sizeTemplateList") if isinstance(data, dict) else None)
                errors.pop(lookup, None)
                for key in unfinished:
                    del refresh[key]
                if unfinished and not templates[cid]:
                    # An interruption in the following rule loop must not let
                    # unvisited shops silently retain outdated exemptions.
                    for shop in shops:
                        required.pop(f"{shop}:{cid}", None)
            except MiaoshouError as exc:
                errors[lookup] = str(exc)
                if isinstance(exc, MiaoshouGlobalError):
                    raise
        if catalog is not None and not rules_checked and templates.get(cid) == [] and lookup not in errors:
            _read_missing_rules(catalog, cid, shops, required, errors)
        for shop, rows in shops.items():
            key = f"{shop}:{cid}"
            rule_error = "rule:" + key
            if lookup not in errors and templates.get(cid):
                continue
            error = errors.get(lookup) or errors.get(rule_error)
            if error:
                issues.append(dict(cid=cid, products=rows, message=error))
            elif required.get(key) is False:
                continue
            elif cid not in templates or key not in required:
                pending += len(rows)
            else:
                missing.setdefault(cid, []).extend(rows)
        if progress:
            progress(len(current), len(current), checked, len(categories))

    # The category tree is only needed for opening an actual gap in the editor.
    wanted = {cid for cid in missing if cid not in paths or refresh_all}
    if catalog is not None and wanted and hasattr(catalog, "category_tree"):
        try:
            tree = catalog.category_tree(refresh=True) if refresh_all else catalog.category_tree()
            resolved = dict(_category_paths(tree, wanted))
            for cid in wanted:
                paths[cid] = resolved.get(cid, [])
        except MiaoshouGlobalError:
            raise
        except MiaoshouError:
            pass
    items = [dict(cid=cid, products=rows) for cid, rows in missing.items()]
    for item in items + issues:
        cid = item["cid"]
        path = paths.get(cid)
        item.update(category_name=path[-1] if path else names.get(cid, ""), category_path=" > ".join(path or ()))
    return dict(items=items, issues=issues, category_count=len(categories), product_count=len(current),
                pending_count=pending)
