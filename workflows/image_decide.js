async function main({params}) {
  function parse(raw) {
    try { return typeof raw === 'string' ? JSON.parse(raw.trim().replace(/^\x60{3}(?:json)?\s*|\s*\x60{3}$/gi,'')) : raw }
    catch { return null }
  }
  const task = parse(params.mode) || {}
  const a = parse(params.audit) || {}
  const image = params.source_image
  const hosted = typeof image === 'string' ? image : image?.url || image?.image_url || ''
  const candidate = task.mode === 'candidate'
  const source = (candidate || task.mode === 'upload') ? hosted : task.source_image || hosted
  const r = {protocol:3,category:'other',kind:'original',verified:false,edited:false,score:0,url:source}
  function done(status, reason) {
    return {report:JSON.stringify({...r,status,reason:String(reason).slice(0,360)})}
  }
  if (!/^https?:\/\//i.test(source)) return done('rejected','未取得商品图片链接')
  if (task.mode==='upload') return done('uploaded','已取得上传图片')
  if (!['auto','edit','audit','candidate'].includes(task.mode)) return done('rejected','任务类型无效')
  if (a.category==='ad' || a.category==='other' || a.action==='reject' || a.action==='review') {
    if (a.category==='ad') r.category='ad'
    return done('rejected',a.reason || '图片不符合要求，已自动跳过')
  }
  if (!['product','detail','scene'].includes(a.category) || !['keep','erase'].includes(a.action) ||
      !Number.isInteger(a.score) || a.score<0 || a.score>100 || typeof a.reason!=='string' || !a.reason.trim() ||
      typeof a.clean!=='boolean' || typeof a.complete!=='boolean' || typeof a.unlocated!=='boolean' ||
      !Array.isArray(a.erase_ids) || !Array.isArray(a.print_ids))
    return done('retry','图片分类字段不完整')
  r.category=a.category
  r.score=a.score
  const rows = task.ocr || []
  const all = [...a.erase_ids,...a.print_ids]
  if (!Array.isArray(rows) || all.length!==rows.length || new Set(all).size!==all.length ||
      all.some(id=>!Number.isInteger(id) || id<1 || rows[id-1]?.id!==id))
    return done('retry','文字区域编号不完整或冲突')
  r.erase_ids=a.erase_ids
  r.print_ids=a.print_ids
  if (a.unlocated || !a.complete) return done('rejected','额外叠字未定位或画面不完整。'+a.reason)
  if (a.action==='keep' && !a.erase_ids.length && a.clean && task.mode!=='edit') {
    r.verified=true
    return done('approved',a.reason)
  }
  if (candidate || task.mode==='audit' || !a.erase_ids.length || task.allow_edit!==true || task.auto_edit!==true)
    return done('rejected','未取得可用的无叠字图片。'+a.reason)
  r.operation='erase'
  return done('local_edit',a.reason)
}
