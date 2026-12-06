// Loaded by template_editor.py. Miaoshou exposes a URL for the tab, but creation is a dialog.
const url = 'https://erp.91miaoshou.com/pddkj/move_collect/template_management/sizeChart'
const input = '[role="dialog"][aria-label="创建尺码表模板"] .category-selector input'

async function openForm(page, path) {
  await page.goto(url)
  const create = 'loc=role:button[name="创建尺码表模板"]'
  await page.waitForSelector(create, { state: 'visible', timeout: 12000 })
  if (new URL(await page.url()).origin !== new URL(url).origin) throw new Error('请先登录妙手')
  await page.click(create)
  await page.waitForSelector(input, { state: 'visible', timeout: 6000 })
  if (!path) return false

  // A leaf name can occur in several branches. Only select a unique full path.
  const parts = path.split(' > ')
  const expected = parts.join('/')
  await page.click(input)
  // The picker mounts before its category tree arrives. Searching earlier gives an empty list.
  const ready = await page.waitForFunction(root =>
    [...document.querySelectorAll('li.jx-cascader-node')].some(el => el.offsetWidth && el.innerText.trim() === root),
    parts[0], { timeout: 8000 }).catch(() => false)
  if (!ready) return false
  await page.fill(input, parts.at(-1))
  const option = 'li.jx-cascader__suggestion-item'
  await page.waitForFunction(({ option, expected }) =>
    [...document.querySelectorAll(option)].some(el => el.offsetWidth && el.innerText.trim() === expected),
    { option, expected }, { timeout: 6000 }).catch(() => {})
  const clicked = await page.evaluate(({ option, expected }) => {
    const matches = [...document.querySelectorAll(option)].filter(el => el.offsetWidth && el.innerText.trim() === expected)
    if (matches.length !== 1) return false
    matches[0].click()
    return true
  }, { option, expected })
  return clicked && await page.waitForFunction(({ input, expected }) =>
    document.querySelector(input)?.value === expected, { input, expected }, { timeout: 3000 }).catch(() => false)
}

const task = await taskSpace('妙手 · 新建尺码表 ' + Date.now())
const page = task.page('p1')
let status = 'failed'
try {
  status = await openForm(page, category) ? 'selected' : 'open'
} finally {
  // Leave the operator in charge of choosing measurements and saving the template.
  await task.finish({ keep: status === 'failed' ? [] : [page.label] })
}
console.log('editor:' + status)
