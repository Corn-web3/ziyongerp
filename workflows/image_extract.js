async function main({params}) {
  const r = JSON.parse(params.report)
  const urls = params.candidate?.data?.image_urls
  const image = params.plugin_code === 0 && params.candidate?.code === 10000 && Array.isArray(urls)
    ? urls.find(u=>typeof u==='string' && /^https?:\/\//i.test(u) && u!==r.url) || '' : ''
  r.url = image
  r.reason = image ? '候选图待复检' : '未取得独立候选图'
  return {state:image?'verify':'empty', image, report:JSON.stringify(r)}
}
