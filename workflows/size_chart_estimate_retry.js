// Coze code node: one text repair can complete a partially decoded response without reading images again.
async function main({params}) {
  const parse = x => typeof x === "string" ? JSON.parse(x) : x;
  const ctx = parse(params.context), chart = parse(params.size_chart);
  const rows = chart.size_rows || [];
  const original = ctx.route;
  const visual = chart.estimation?.visual_evidence;
  const done = {route:"done",retry_context:""};
  if (!["text","vision"].includes(original) || (!ctx.required && original === "vision" && !visual) ||
      !ctx.sizes.length || !ctx.fields.length || chart.generation_complete || chart.ready_for_writeback) return done;
  const known = new Map(ctx.anchors.map(a => [JSON.stringify([a.size,a.field]),a]));
  for (const row of rows) for (const cell of row.cells) {
    known.set(JSON.stringify([row.size,cell.field]),{size:row.size,...cell});
  }
  const missing = [];
  const blocked = new Set((ctx.blocked || []).map(c => JSON.stringify([c.size,c.field])));
  for (const size of ctx.sizes) for (const field of ctx.fields) {
    const key=JSON.stringify([size,field]);
    if (!known.has(key) && !blocked.has(key))
      missing.push({size,field,unit:(ctx.gramFields || []).includes(field) ? "g" : "mm",id:String(missing.length+1)});
  }
  if (!missing.length) return done;
  return {route:"retry",retry_context:JSON.stringify({...ctx,route:"text",visual_evidence:visual || "",
    text_only:ctx.text_only || (original === "vision" && !visual),
    anchors:[...known.values()],missing})};
}
