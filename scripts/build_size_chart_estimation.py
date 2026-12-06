"""Add or refresh the size estimation branch in a downloaded Temu_Product_Prep canvas."""

import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "workflows"
START, DISCOVERY, COLLECT = "100001", "2114410", "2057106"
PREPARE, NEEDS_MODEL, KEEP, NEEDS_IMAGE, VISION, TEXT, MODEL_JOIN, BRANCH_JOIN, FINALIZE = (
    str(i) for i in range(2114801, 2114810)
)
RETRY_PREPARE, NEEDS_RETRY, RETRY_MODEL, SKIP_RETRY, RETRY_FINALIZE, RETURN = (
    str(i) for i in range(2114810, 2114816)
)


def output(name, image_list=False):
    if image_list:
        return {"name": name, "type": "list", "schema": {"type": "string", "assistType": 2}}
    return {"name": name, "type": "string"}


def reference(name, node_id, field=None, image_list=False):
    port = output(name, image_list)
    del port["name"]
    port["value"] = {
        "type": "ref",
        "rawMeta": {"type": 104, "isVision": True} if image_list else {"type": 1},
        "content": {"blockID": node_id, "name": field or name, "source": "block-output"},
    }
    return {"name": name, "input": port}


def edge(source, target, port=None):
    link = {"sourceNodeID": source, "targetNodeID": target}
    if port:
        link["sourcePortID"] = port
    return link


def count_code_nodes(nodes):
    # Coze counts code inside batches and loops toward the same workflow limit.
    return sum((str(node["type"]) == "5") + count_code_nodes(node.get("blocks") or [])
               for node in nodes)


def build(graph):
    by_id = {node["id"]: node for node in graph["nodes"]}
    main_ids = {str(i) for i in range(2114801, 2114810)} - {KEEP}
    retry_ids = {str(i) for i in range(2114810, 2114816)} - {SKIP_RETRY}
    owned = (main_ids | retry_ids) & by_id.keys()
    for group in (main_ids, retry_ids):
        if owned & group and not group <= owned:
            raise ValueError("Incomplete estimation branch or an existing node ID collision")
    # Migrate the earlier draft's two pass-throughs. A selector can feed its merge directly.
    for old_id, title, before, after_id, port in [
        (KEEP, "尺码满足要求或无需估算", NEEDS_MODEL, BRANCH_JOIN, "true"),
        (SKIP_RETRY, "直接使用首轮尺码表", NEEDS_RETRY, RETURN, "false"),
    ]:
        if old_id not in by_id:
            continue
        if by_id[old_id]["data"]["nodeMeta"]["title"] != title:
            raise ValueError(f"Unexpected node at {old_id}")
        old_edges = [e for e in graph["edges"] if old_id in (e["sourceNodeID"], e["targetNodeID"])]
        if len(old_edges) != 2 or edge(before, old_id, port) not in old_edges or edge(old_id, after_id) not in old_edges:
            raise ValueError("A pass-through node was independently edited; please inspect")
        graph["nodes"].remove(by_id[old_id])
        for old_edge in old_edges:
            graph["edges"].remove(old_edge)
        graph["edges"].append(edge(before, after_id, port))

    # Change only the old chart coverage check, preserving any independent editing on the source node.
    source_inputs = by_id["2114401"]["data"]["inputs"]
    downloaded = source_inputs["code"]
    updated = (SOURCE / "size_chart_sources.js").read_text()
    first = "  const charts = list(draft.sizeCharts);"
    after = "  const rule = product.rules?.requiredSizeChart"
    def section(code):
        if code.count(first) != 1 or code.count(after) != 1:
            raise ValueError("Could not locate existing size chart coverage check")
        return code[code.index(first):code.index(after, code.index(first))]
    current_check, updated_check = section(downloaded), section(updated)
    if current_check != updated_check:
        old_digest = "85aacd31deada91e58d2327aa4b1ec182ebc883a31f51be1e3583df6962d3a59"
        if sha256(current_check.encode()).hexdigest() != old_digest:
            raise ValueError("Coverage check was independently modified; please inspect before merging")
        source_inputs["code"] = downloaded.replace(current_check, updated_check, 1)
    size_terms = "  const sizeTerms = /"
    old_terms = size_terms + "尺码|尺寸|"
    new_terms = size_terms + r"净重|net\s*weight|尺码|尺寸|"
    if new_terms not in source_inputs["code"]:
        if source_inputs["code"].count(old_terms) != 1:
            raise ValueError("Size source text filter was independently modified")
        source_inputs["code"] = source_inputs["code"].replace(old_terms, new_terms, 1)
    # Skip expensive size-chart text/image extraction when Miaoshou explicitly marks the category unsupported.
    old_tail = """  const rule = product.rules?.requiredSizeChart ?? product.size_chart_required;
  const required = (typeof rule === "boolean") ? rule : null;
  const images = [...found.values()].sort((a,b) => a.rank - b.rank);
  const context = {title: draft.title || source.title || product.source_title || "", sizes, template, required,
    existing, texts, image_paths: images.map(item => item.path)};
  const textRoute = !existing && texts.some(item => /\\d/.test(item.text)) ? "read" : "skip";
  return {context: JSON.stringify(context), text_route: textRoute,
    image_tasks: existing ? [] : images.map(({url,path}) => JSON.stringify({url,path}))};
}"""
    new_tail = updated[updated.index("  const rule = product.rules?.requiredSizeChart"):]
    if new_tail not in source_inputs["code"]:
        if source_inputs["code"].count(old_tail) != 1:
            raise ValueError("Size source tail was independently modified; please inspect")
        source_inputs["code"] = source_inputs["code"].replace(old_tail, new_tail, 1)

    # Apply the same evidence rules on the initial, follow-up and retry image reads.
    def refresh_prompt(node, filename, *previous_hashes):
        settings = node["data"]["inputs"]["llmParam"]
        system = next(param for param in settings if param["name"] == "systemPrompt")["input"]["value"]
        current, desired = system["content"], (SOURCE / filename).read_text()
        if current != desired and sha256(current.encode()).hexdigest() not in previous_hashes:
            raise ValueError(f"Independently edited extraction prompt in node {node['id']}")
        system["content"] = desired

    def model_retry(node, attempts):
        # Coze's empty output on a transient model error is terminal without retries.
        node["data"]["inputs"]["settingOnError"]["retryTimes"] = attempts

    refresh_prompt(by_id["2114403"], "size_chart_text_prompt.txt",
                   "e6be93d90dd35dea5a77d0e463508ef6802f70d67362ea11141d71dc335c3fce",
                   "ca50c1786af7a8839d441fa60f45deb4ead65a38d0c78867898c8443c41206ab")
    model_retry(by_id["2114403"], 1)
    for batch_id, vision_id in (("2114407", "2114502"), ("2114409", "2114602"), ("2114412", "2114702")):
        batch = by_id[batch_id]
        # The independent SKU and attribute branches also read images. Leave room
        # for them and keep the source image order within this chart branch.
        batch["data"]["inputs"]["concurrentSize"]["value"]["content"] = 1
        vision = next(node for node in batch["blocks"] if node["id"] == vision_id)
        refresh_prompt(vision, "size_chart_image_prompt.txt",
                       "12218b5de98cb0e4b7dd779757000698191684ef8a26e43cf26c896b37dacc3d",
                       "28a44ab7983c62b88e6d017c6d72e1bf5d95a7e975277d1bcab66bbf15329766")
        model_retry(vision, 1)

    # Cap all parallel image/SKU batches to 1 and enable 1 transient retry on non-chart LLM/plugin nodes
    # so a single product stays within Coze's model & SeedEdit concurrency limits.
    for batch_id in ("1954403", "2068102", "2097200"):
        if batch_id in by_id:
            by_id[batch_id]["data"]["inputs"]["concurrentSize"]["value"]["content"] = 1
    retry_targets = {"1763202", "1973301", "1973304", "20950102", "20950003", "20950202",
                     "2057103", "2068112", "2078103", "2097212"}
    def apply_retries(node_list):
        for item in node_list:
            if item["id"] in retry_targets and "settingOnError" in item.get("data", {}).get("inputs", {}):
                if item["data"]["inputs"]["settingOnError"].get("retryTimes", 0) < 1:
                    item["data"]["inputs"]["settingOnError"]["retryTimes"] = 1
            apply_retries(item.get("blocks") or [])
    apply_retries(graph["nodes"])

    def node(template, new_id, title, x, y):
        if new_id in owned and by_id[new_id]["data"]["nodeMeta"]["title"] != title:
            raise ValueError(f"Unexpected node at {new_id}")
        copied = deepcopy(template)
        copied["id"] = new_id
        copied["meta"] = deepcopy(by_id[new_id]["meta"]) if new_id in owned else {
            "position": {"x": x, "y": y}
        }
        copied["data"]["nodeMeta"]["title"] = title
        return copied

    def code(new_id, title, x, y, body, params, outputs):
        result = node(by_id[DISCOVERY], new_id, title, x, y)
        result["data"]["inputs"].update(code=body, inputParameters=params)
        result["data"]["outputs"] = outputs
        return result

    def condition(new_id, title, x, y, expected, upstream=PREPARE):
        result = node(by_id["2114402"], new_id, title, x, y)
        check = result["data"]["inputs"]["branches"][0]["condition"]["conditions"][0]
        check["left"] = {"input": reference("route", upstream)["input"]}
        check["right"]["input"]["value"]["content"] = expected
        return result

    def combine(new_id, title, x, y, sources, name="estimate"):
        result = node(by_id["2114405"], new_id, title, x, y)
        group = result["data"]["inputs"]["mergeGroups"][0]
        group["name"] = name
        group["variables"] = [
            reference(name, ident, field)["input"] for ident, field in sources
        ]
        result["data"]["outputs"] = [output(name)]
        return result

    def model(new_id, title, x, y, use_images):
        if use_images:
            template = next(n for n in by_id["2114407"]["blocks"] if n["id"] == "2114502")
        else:
            template = by_id["2114403"]
        result = node(template, new_id, title, x, y)
        inputs = result["data"]["inputs"]
        system_prompt = (SOURCE / "size_chart_estimate_prompt.txt").read_text()
        inputs["inputParameters"] = [reference("context", PREPARE)]
        prompt = "依据商品和已有尺码资料，逐项估算缺失的测量值。\n{{context}}"
        if use_images:
            inputs["inputParameters"].append(reference("images", PREPARE, image_list=True))
            prompt = "查看本商品的实物图，依据品类、版型、可比物和尺码创建估算表。\n{{context}}\n{{images}}"
        if new_id == RETRY_MODEL:
            inputs["inputParameters"] = [reference("context", RETRY_PREPARE, "retry_context")]
            prompt = "逐个补上 missing 中的每一个尺码和测量字段。参照已核对过的数值和商品资料，并按系统指定的 JSON 结构回复。\n{{context}}"
            system_prompt += (
                "\n本次是纯文字的补填。若上下文已有 visual_evidence，直接使用第一轮对实物图的描述。"
                "只返回 missing 中尚缺的单元格。按每项 unit 使用对应的 values_mm 或 values_g，"
                "所有缺项 id 各出现一次，值为正数，写明各自的推断依据。"
            )
        settings = {param["name"]: param["input"] for param in inputs["llmParam"]}
        for key, value in {
            "systemPrompt": system_prompt,
            "prompt": prompt,
            "maxTokens": "8192",
            "temperature": "0.1",
        }.items():
            settings[key]["value"]["content"] = value
        for param in settings["parameters"].get("schema", []):
            if param["name"] == "max_completion_tokens":
                param["input"]["value"]["content"] = "8192"
        model_retry(result, 2 if new_id == RETRY_MODEL else 1)
        return result

    discovered = reference("size_chart", DISCOVERY)
    finalizer = (SOURCE / "size_chart_estimate_finalize.js").read_text()
    prepare = (SOURCE / "size_chart_estimate_prepare.js").read_text()
    if prepare.count("async function main(") != 1:
        raise ValueError("Could not find preparation function")
    prepare = (prepare.replace("async function main(", "async function prepareChart(", 1) +
               '\nasync function main(input) {return {...await prepareChart(input),empty_estimate:"{}"};}')
    nodes = [
        code(PREPARE, "尺码表 · 整理已知尺码与缺项", 8350, 3570,
             prepare,
             [reference("input", START), discovered],
             [output("context"), output("route"), output("images", True), output("empty_estimate")]),
        condition(NEEDS_MODEL, "尺码表是否可直接保留", 8350, 3780, "complete"),
        condition(NEEDS_IMAGE, "尺码缺项是否需要识图新建", 8720, 4030, "vision"),
        model(VISION, "无尺码资料 · 看商品图估算新表", 8520, 4290, True),
        model(TEXT, "有尺码依据 · 补估缺失测量值", 9010, 4290, False),
        combine(MODEL_JOIN, "汇合识图与尺码补估", 8720, 4540, [(VISION, "output"), (TEXT, "output")]),
        combine(BRANCH_JOIN, "汇合沿用与推断尺码", 8350, 4780, [(MODEL_JOIN, "estimate"), (PREPARE, "empty_estimate")]),
        code(FINALIZE, "尺码表 · 核验并标记逐格推断", 8350, 5020,
             finalizer,
             [reference("context", PREPARE), discovered, reference("estimate", BRANCH_JOIN)],
             [output("size_chart")]),
    ]
    links = [
        edge(DISCOVERY, PREPARE), edge(PREPARE, NEEDS_MODEL),
        edge(NEEDS_MODEL, BRANCH_JOIN, "true"), edge(NEEDS_MODEL, NEEDS_IMAGE, "false"),
        edge(NEEDS_IMAGE, VISION, "true"), edge(NEEDS_IMAGE, TEXT, "false"),
        edge(VISION, MODEL_JOIN), edge(TEXT, MODEL_JOIN),
        edge(MODEL_JOIN, BRANCH_JOIN),
        edge(BRANCH_JOIN, FINALIZE),
    ]
    if not main_ids <= owned:
        graph["edges"].remove(edge(DISCOVERY, COLLECT))
        graph["edges"].extend(links)
    elif not all(link in graph["edges"] for link in links):
        raise ValueError("Existing estimation branch has a changed connection")

    first_result = reference("size_chart", FINALIZE)
    retry_preparer = (SOURCE / "size_chart_estimate_retry.js").read_text()
    retry_merger = (SOURCE / "size_chart_estimate_retry_merge.js").read_text()
    normalize = "async function main("
    if finalizer.count(normalize) != 1 or retry_merger.count(normalize) != 1:
        raise ValueError("Could not find the chart finalizers")
    retry_final = (
        retry_merger.replace(normalize, "async function mergeEstimates(", 1) + "\n" +
        finalizer.replace(normalize, "async function checkChart(", 1) + "\n" +
        "async function main({params}) {\n"
        "  const merged = await mergeEstimates({params});\n"
        "  return await checkChart({params:{...params,estimate:merged.estimate}});\n}"
    )
    nodes.extend([
        code(RETRY_PREPARE, "尺码表 · 查找仍缺的测量值", 8350, 5260, retry_preparer,
             [reference("context", PREPARE), first_result],
             [output("retry_context"), output("route")]),
        condition(NEEDS_RETRY, "是否需再补一次尺码", 8350, 5500, "retry", RETRY_PREPARE),
        model(RETRY_MODEL, "沿用已有依据补全遗漏尺码", 8080, 5740, False),
        code(RETRY_FINALIZE, "复核补填并保留原有尺码值", 8080, 5970, retry_final,
             [reference("context", PREPARE), reference("retry", RETRY_MODEL, "output"), first_result],
             [output("size_chart")]),
        combine(RETURN, "汇合最终商品尺码表", 8350, 6200,
                [(RETRY_FINALIZE, "size_chart"), (FINALIZE, "size_chart")], "size_chart"),
    ])
    retry_links = [edge(FINALIZE, RETRY_PREPARE), edge(RETRY_PREPARE, NEEDS_RETRY),
                   edge(NEEDS_RETRY, RETRY_MODEL, "true"), edge(NEEDS_RETRY, RETURN, "false"),
                   edge(RETRY_MODEL, RETRY_FINALIZE), edge(RETRY_FINALIZE, RETURN),
                   edge(RETURN, COLLECT)]
    if not retry_ids <= owned:
        if main_ids <= owned:
            graph["edges"].remove(edge(FINALIZE, COLLECT))
        graph["edges"].extend(retry_links)
    elif not all(link in graph["edges"] for link in retry_links):
        raise ValueError("Existing retry branch has a changed connection")
    replacements = {n["id"]: n for n in nodes}
    graph["nodes"] = [replacements.get(n["id"], n) for n in graph["nodes"]]
    graph["nodes"].extend(n for n in nodes if n["id"] not in owned)

    collector = by_id[COLLECT]["data"]["inputs"]
    binding = next(p for p in collector["inputParameters"] if p["name"] == "discovered_chart")
    ref = binding["input"]["value"]["content"]
    if ref["blockID"] not in {DISCOVERY, FINALIZE, RETURN} or ref["name"] != "size_chart":
        raise ValueError("Unexpected input of the final collector")
    ref["blockID"] = RETURN
    old = "previousChart.rows?.length && !foundChart.rows.length && !foundChart.observations.length"
    mid = "previousChart.rows?.length && !foundChart.size_rows?.length && !foundChart.rows.length && !foundChart.observations.length && foundChart.status !== \"沿用妙手已有尺码表\""
    safe = (mid + ' && foundChart.required !== true && foundChart.status !== "类目不支持尺码模板"')
    if safe not in collector["code"]:
        if mid in collector["code"]:
            collector["code"] = collector["code"].replace(mid, safe, 1)
        elif old in collector["code"]:
            collector["code"] = collector["code"].replace(old, safe.replace(' && foundChart.status !== "沿用妙手已有尺码表"', ""), 1)
        else:
            raise ValueError("Collector's size chart fallback changed; please inspect")
    # Remove the hard throw on incomplete required charts so the rest of the generated product
    # survives rate limits and the workbench can repair missing size cells via Temu_Size_Chart_Repair.
    old_guard = '''  if (foundChart.required === true && foundChart.status !== "沿用妙手已有尺码表" &&
      (foundChart.generation_complete === false || ![...(foundChart.size_rows || []), ...(foundChart.rows || [])]
        .some(row => row?.cells?.length))) {
    throw Error("必填商品尺码表生成不完整：" + (foundChart.issues || []).join("；"));
  }
'''
    if old_guard in collector["code"]:
        collector["code"] = collector["code"].replace(old_guard, "", 1)
    code_count = count_code_nodes(graph["nodes"])
    if code_count > 50:
        raise ValueError(f"Coze supports up to 50 code nodes per workflow, found {code_count}")
    return graph


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("draft", type=Path)
    parser.add_argument("result", type=Path)
    args = parser.parse_args()
    graph = build(json.loads(args.draft.read_text()))
    args.result.write_text(json.dumps(graph, ensure_ascii=False, separators=(",", ":")))
