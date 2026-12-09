export const target = 5

// Historical review items are never eligible for selection, including cached
// scenes from before automated comparison against the reference was required.
function displayItem(item) {
  if (item.status === 'pending') return { ...item, kind: '未处理' }
  if (item.status === 'approved' && item.verified === true && !item.manual &&
      item.category !== 'dimensions' && !['尺寸已处理', '人工确认'].includes(item.kind) &&
      (item.manual_adopted === true
        ? item.kind === '直接选用' && item.automatic === false
        : item.kind !== '直接选用' && (!item.generated || (item.category === 'scene' && item.auto_verified === true)))) return item
  const reason = item.generated && item.status === 'review'
    ? '旧场景图未通过新版自动检查。'
    : item.status === 'approved' ? '旧图片缺少有效的自动检查记录。'
      : item.reason?.replace(/[，。]?(?:请|需要?|待)人工(?:复核|确认|核对)。?$/, '').trim()
  return { ...item, status: 'rejected', kind: '已跳过', reason: reason || '图片未通过自动检查。' }
}

export function canAdopt(item) {
  if (!item || item.status === 'approved') return false
  if (item.generated) {
    return typeof item.failed_candidate === 'string' && /^https?:\/\//i.test(item.failed_candidate) &&
      item.failed_candidate !== item.original
  }
  return typeof item.original === 'string' && /^https?:\/\//i.test(item.original)
}

export function imageGroups(plan, ids) {
  const groups = { main: [], spare: [], pending: [], rejected: [] }
  const approved = new Map()
  for (const row of plan.items) {
    const item = displayItem(row)
    if (item.status === 'approved') approved.set(item.id, item)
    else groups[item.status].push(item)
  }
  for (const id of ids) {
    if (approved.has(id)) groups.main.push(approved.get(id))
    approved.delete(id)
  }
  groups.spare = Array.from(approved.values())
  return groups
}

// Only the saved, approved selection can be submitted. Unchecked sources
// must not fill gaps in the order when a card is moved or removed.
export function moveImage(ids, from, to) {
  if (from < 0 || from >= ids.length || to < 0 || to >= ids.length || from === to) return ids
  const next = [...ids]
  next.splice(to, 0, next.splice(from, 1)[0])
  return next
}

export function imageLock(product) {
  if (!product.generation_id || !product.has_generation) return '当前记录仅供查看。'
  if (product.listed === false) return '商品已移出采集箱。'
  if (product.job_status === 'running') return '商品正在生成，请稍后再处理图片。'
  if (product.preflight?.status === 'running') return '正在预检，请稍后再处理图片。'
  if (['running', 'success', 'unknown'].includes(product.writeback?.status)) return '当前已有回传记录，图片仅供查看。'
  return ''
}

export function importPayload(file, address) {
  if (!file) {
    let url
    try { url = new URL(address.trim()) } catch { throw new Error('请输入有效的 HTTPS 图片地址。') }
    if (url.protocol !== 'https:' || url.username || url.password) throw new Error('请输入不含账号密码的 HTTPS 图片地址。')
    return { url: url.href }
  }
  if (!['image/jpeg', 'image/webp', 'image/png'].includes(file.type) || file.size > 5 * 1024 ** 2 || !file.size) {
    throw new Error('请选择 5 MB 以内的 JPEG、PNG 或 WebP 图片。')
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve({ file: reader.result })
    reader.onerror = () => reject(new Error('无法读取图片，请重新选择。'))
    reader.readAsDataURL(file)
  })
}

export function hasReference(items) {
  return items.some(item => displayItem(item).status === 'approved' && !item.generated &&
    (item.category === 'product' || item.category === 'scene'))
}

export function imageFeedback(plan, action, id) {
  if (action === 'select') return '已保存主图顺序和选择。'
  if (action === 'process') return '图片已重新处理，其他商品资料未改动。'
  const row = id ? plan.items.find(item => item.id === id) : plan.items.at(-1)
  if (!row) return '图片处理已完成。'
  const item = displayItem(row)
  if (item.status !== 'approved') return [item.kind, item.reason].filter(Boolean).join(' · ')
  const index = plan.selected.indexOf(item.id)
  return item.kind + (index === -1 ? '，已放入备用图片。' : '，当前为第 ' + (index + 1) + ' 张主图。')
}
