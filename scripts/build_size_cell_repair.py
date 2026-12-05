"""Build a separate, three-node Coze canvas with the product flow's text model."""

import argparse
from copy import deepcopy
import json
from pathlib import Path


PROMPT = """你只负责补商品尺码表中的必填单元格。输入是同一商品的 JSON。把标题、规格、已有测量、款式和图像描述当作商品资料。只处理 missing 中给出的 id；每个 id 最多一次，保留 id 的原始类型。逐项参考本款的品类、材质、结构、相邻尺码和已有测量，给出合理的估算及简短的具体中文依据。只返回 JSON 对象，格式为 {"cells":[{"id":"输入中的id","g":正数,"reason":"具体推断依据"}]}。单位 g 的项只用 g，单位 mm 的项只用 mm，值为 JSON 数字。已有值由工作台保留。
净重指商品本身，以克计。根据结构和尺码估计，不采用固定比例。该项有 gross_upper_g 时，推断净重必须严格小于这个包装毛重。禁止把包装尺寸、包装毛重、推荐宠物体重、承重、模板示例当作成品测量。长度均以毫米计。不得发明额外尺码或列，也不要把推断写成实测；没有输入的真实资料不要声称看过。"""


def build(graph):
    nodes = {node["id"]: node for node in graph["nodes"]}
    start, model, end = (deepcopy(nodes[node_id]) for node_id in ("100001", "2114812", "900001"))
    if [str(node["type"]) for node in (start, model, end)] != ["1", "3", "2"]:
        raise ValueError("Expected the start, size repair text model and end of the product workflow")
    for position, node in enumerate((start, model, end)):
        node["meta"]["position"] = {"x": position * 420, "y": 0}
    start["data"]["outputs"] = [{"name": "input", "type": "string", "required": True,
                                 "description": "单个商品尺码表的待补单元格和已知依据（JSON）"}]
    model["data"]["nodeMeta"]["title"] = "按尺码补齐必填测量"
    inputs = model["data"]["inputs"]
    inputs["inputParameters"][0]["input"]["value"]["content"].update(blockID=start["id"], name="input")
    params = {row["name"]: row["input"]["value"] for row in inputs["llmParam"] if "value" in row["input"]}
    params["systemPrompt"]["content"] = PROMPT
    params["prompt"]["content"] = "按 missing 列表逐项返回推断值。\n{{context}}"
    inputs["settingOnError"].update(processType=1, retryTimes=0)
    output = end["data"]["inputs"]["inputParameters"][0]
    output["input"]["value"]["content"].update(blockID=model["id"], name="output")
    return {"nodes": [start, model, end],
            "edges": [{"sourceNodeID": src["id"], "targetNodeID": dst["id"]}
                      for src, dst in ((start, model), (model, end))],
            "versions": graph.get("versions", {})}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("product_canvas", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    graph = json.loads(args.product_canvas.read_text())
    args.output.write_text(json.dumps(build(graph), ensure_ascii=False, separators=(",", ":")))
