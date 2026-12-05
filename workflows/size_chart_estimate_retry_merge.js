// Coze code node: merge only the missing addressed cells from one text retry.
async function main({params}) {
  function parse(x) {
    if (typeof x !== "string") return x;
    try {return JSON.parse(x.trim().replace(/^```(?:json)?\s*|\s*```$/gi,""));} catch {return {};}
  }
  const ctx=parse(params.context), chart=parse(params.size_chart), retry=parse(params.retry) || {};
  const bySize=new Map(ctx.sizes.map(s => [s,[]]));
  const known=new Set(ctx.anchors.map(a => JSON.stringify([a.size,a.field])));
  for (const row of chart.size_rows || []) {
    if (!bySize.has(row.size)) continue;
    for (const cell of row.cells) {
      bySize.get(row.size).push(cell);
      known.add(JSON.stringify([row.size,cell.field]));
    }
  }
  const missing=[];
  const grams = new Set(ctx.gramFields || []);
  const blocked = new Set((ctx.blocked || []).map(c => JSON.stringify([c.size,c.field])));
  for (const size of ctx.sizes) for (const field of ctx.fields) {
    const key=JSON.stringify([size,field]);
    if (!known.has(key) && !blocked.has(key)) missing.push({size,field,id:String(missing.length+1)});
  }
  for (const unit of ["mm","g"]) {
    const values=retry["values_"+unit], tasks=missing.filter(t => (grams.has(t.field) ? "g" : "mm") === unit);
    if (values && typeof values === "object" && !Array.isArray(values) &&
        tasks.length === Object.keys(values).length && tasks.every(t => Object.hasOwn(values,t.id))) {
      for (const t of tasks) bySize.get(t.size).push({field:t.field,[unit]:values[t.id],reason:retry.reasons?.[t.id] || retry.reason});
    }
  }
  for (const row of Array.isArray(retry.size_rows) ? retry.size_rows : []) {
    if (!bySize.has(row?.size) || !Array.isArray(row.cells)) continue;
    const rowReason = row.reason || row.cells.find(c => c && !c.field && c.mm == null && c.reason)?.reason;
    for (const cell of row.cells) {
      if (cell && ctx.fields.includes(cell.field) && !known.has(JSON.stringify([row.size,cell.field])))
        bySize.get(row.size).push({...cell,reason:cell.reason || rowReason || retry.reason});
    }
  }
  return {estimate:JSON.stringify({visual_evidence:chart.estimation?.visual_evidence || "",
    size_rows:[...bySize].map(([size,cells]) => ({size,cells}))})};
}
