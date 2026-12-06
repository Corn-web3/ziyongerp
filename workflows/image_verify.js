async function main({params}) {
  const r = JSON.parse(params.report)
  let v
  try { v = JSON.parse(String(params.inspection).trim().replace(/^\x60{3}(?:json)?\s*|\s*\x60{3}$/gi,'')) } catch {}
  let check
  try { check = JSON.parse(String(params.clean_result).trim().replace(/^\x60{3}(?:json)?\s*|\s*\x60{3}$/gi,'')) } catch {}
  const clean = check?.clean===true && typeof check.remaining==='string' && !check.remaining.trim()
  const same = nums=>Array.isArray(nums) && nums.length===r.numbers?.length && nums.every((n,i)=>String(n)===r.numbers[i])
  const sizes = v?.dimensions_ok===true && ((r.category!=='dimensions' && !r.numbers?.length && !v?.source_numbers?.length && !v?.candidate_numbers?.length) || (v?.dimensions_ok===true && r.numbers?.length>0 && same(v.source_numbers) && same(v.candidate_numbers)))
  const structure = r.kind!=='generated' || (v?.scene_ok===true && v.structure_ok===true && typeof v.structure_check==='string' && !!v.structure_check.trim())
  const valid = v?.faithful===true && clean && Array.isArray(v.differences) && !v.differences.length && v.complete===true && sizes &&
    structure && typeof v.reason==='string' && !!v.reason.trim()
  r.verified = !!valid
  r.status = valid ? 'approved' : r.kind==='generated' ? 'rejected' : 'retry'
  r.auto_verified = r.kind==='generated' && !!valid
  r.reason = !clean ? String(check?.remaining || check?.reason || '候选图残字审核未返回结论').slice(0,400) : !sizes ? '尺寸数字或标注未能逐项核对一致' : !structure ? '场景或主体结构未通过核对。'+String(v?.structure_check||v?.reason||'缺少结构对照').slice(0,300) : !valid ? '主体一致性或画面完整性未通过。'+String(v?.differences?.join?.('、')||v?.reason||'复检未返回完整结论').slice(0,300) : v.reason.slice(0,400)
  if (!valid) r.feedback = r.reason
  return {report:JSON.stringify(r)}
}
