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
  const r = {protocol:2,category:'other',kind:'original',verified:false,edited:false,score:0,url:source}
  function done(status, reason) {
    return {report:JSON.stringify({...r,status,reason:String(reason).slice(0,360)})}
  }
  if (!/^https?:\/\//i.test(source)) return done('review','未取得商品图片链接')
  if (task.mode==='upload') return done('uploaded','已取得上传图片')
  if (!['auto','edit','audit','candidate'].includes(task.mode)) return done('review','任务类型无效')
  if (a.category==='ad') {
    r.category='ad'
    return done('rejected',a.reason || '营销广告')
  }
  if (!['product','detail','scene','dimensions','other'].includes(a.category) ||
      !['reject','keep','erase','translate','review'].includes(a.action) ||
      !Number.isFinite(a.score) || a.score<0 || a.score>100 || typeof a.reason!=='string' || !a.reason.trim() ||
      typeof a.text!=='string' || !Array.isArray(a.regions) || !Array.isArray(a.numbers))
    return done('retry','识图字段不完整，需重新审核')
  r.category=a.category
  r.score=a.score
  r.regions=a.regions.filter(v=>typeof v?.text==='string' && v.text.trim()).slice(0,24)
    .map(v=>({text:v.text.trim().slice(0,150),location:String(v.location||'').slice(0,100)}))
  r.text=a.text.trim().slice(0,900)
  const text=[r.text,...r.regions.map(v=>v.text)].join(' ')
  r.numbers=a.numbers.map(String)
  if (a.action==='reject') return done('rejected',a.reason)
  if (a.action==='review' || a.category==='other') return done('review',a.reason)
  const dimensions=a.category==='dimensions'
  if ((dimensions && !r.numbers.length) || r.numbers.some(n=>!/^\d+(?:[.,]\d+)?$/.test(n)))
    return done('review','尺寸数字无法可靠识别')
  const cn=/[\u3400-\u9fff]/.test(text)
  const marketing=/(free shipping|hot sale|discount|www\.|https?:|\d+\s*%\s*off|[¥￥$€]\s*\d|whatsapp|最低价|包邮)/i.test(text)
  if (candidate) {
    if (a.action!=='keep' || cn || marketing || a.clean!==true || a.complete!==true)
      return done('review','候选图未通过残字或画质复检。'+a.reason)
    r.verified=true
    return done('approved',a.reason)
  }
  // This workflow only identifies edit targets. It never repaints a source.
  const translate=dimensions && cn
  if (a.action==='keep' && !cn && !marketing && task.mode!=='edit') {
    r.verified=true
    return done('approved',a.reason)
  }
  if (a.action==='translate' && !dimensions) return done('review','复杂说明不自动翻译')
  if (task.mode==='audit' || task.allow_edit!==true || (translate ? !task.translate_dimensions : !task.auto_edit))
    return done('review','未启用相应修图或已达上限。'+a.reason)
  if (!text.trim() && !dimensions) return done('review','没有可核实的文字区域')
  r.operation=translate ? 'translate' : 'erase'
  return done('local_edit',a.reason)
}
