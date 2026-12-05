import React, { useId, useState } from 'react'
import ResultGallery, { galleryEntries } from './ResultGallery'
import './result-content.css'
import './original-content.css'

const languages = new Intl.DisplayNames(['zh-CN'], { type: 'language' })

function languageName(code) {
  if (code === 'en') return '英文'
  if (code === 'zh') return '中文'
  try {
    return languages.of(code.replaceAll('_', '-')) || code
  } catch {
    return code
  }
}

function scalar(value) {
  return typeof value === 'string' || typeof value === 'number' ? String(value).trim() : ''
}

function list(value) {
  return Array.isArray(value) ? value : []
}

function withUnit(value, unit) {
  return scalar(value) ? [scalar(value), scalar(unit)].filter(Boolean).join(' ') : ''
}

function attributeValue(value) {
  if (!value || typeof value !== 'object') return scalar(value)
  const name = scalar(value.name)
  const amount = scalar(value.numberValue)
  if (amount && name && amount !== name) return name + '（' + withUnit(amount, value.valueUnit) + '）'
  return withUnit(amount || name, value.valueUnit)
}

function Fields({ rows }) {
  return <dl className="original-fields">{rows.map(([label, value], i) =>
    <div key={i}><dt>{label}</dt><dd>{value || '未填写'}</dd></div>
  )}</dl>
}

function AttributeGroup({ title, attributes }) {
  const rows = attributes.filter(Boolean).map(attr => [
    scalar(attr.name) || '未命名属性',
    list(attr.values).map(attributeValue).filter(Boolean).join('、'),
  ])
  return <section className="original-block">
    <h3>{title}</h3>
    {rows.length ? <Fields rows={rows} /> : <p className="original-empty">草稿中暂无{title}。</p>}
  </section>
}

function resolveSkus(draft, saleAttributes) {
  const options = new Map()
  for (const attribute of saleAttributes) {
    for (const value of list(attribute?.values)) {
      const key = scalar(value?.skuKey)
      const label = [scalar(attribute?.name), scalar(value?.name)].filter(Boolean).join(' · ')
      if (key && label) options.set(key, label)
    }
  }
  return Object.entries(draft.skuMap || {}).filter(([, sku]) => sku && typeof sku === 'object').map(([key, sku]) => {
    const spec = key.split(';').filter(Boolean).map(part => options.get(part) || part).join(' / ')
    return { key, sku, name: spec || scalar(sku.itemNum) || key }
  })
}

export function originalImageUrl(value) {
  const input = scalar(typeof value === 'string' ? value : value?.imgUrl)
  try {
    const url = new URL(input.startsWith('//') ? 'https:' + input : input)
    if (['http:', 'https:'].includes(url.protocol) && !url.username && !url.password) return url.href
  } catch {
    return ''
  }
  return ''
}

function draftImages(draft, modules, saleAttributes, skus) {
  const pictures = new Map()
  function add(value, role, sku = '') {
    const url = originalImageUrl(value)
    if (!url) return
    if (!pictures.has(url)) pictures.set(url, { roles: new Set(), skus: new Set() })
    const picture = pictures.get(url)
    picture.roles.add(role)
    if (sku) picture.skus.add(sku)
  }
  for (const item of list(draft.imgUrls)) add(item, '主图')
  if (!pictures.size) add(draft.thumbnail, '商品缩略图')
  for (const module of modules) add(module?.content?.imgUrl, '详情图')
  for (const attr of saleAttributes) {
    for (const value of list(attr?.values)) {
      for (const url of list(value?.imgUrls)) add(url, '款式图', scalar(value?.name))
    }
  }
  for (const { sku, name } of skus) add(sku.imgUrl, 'SKU 图', name)
  for (const url of list(draft.outerPackageImgUrls)) add(url, '外包装图')
  return Array.from(pictures, ([original, { roles, skus }]) => ({
    original, role: [...roles].join('、'), sku: [...skus].join(' / '),
  }))
}

function SkuDetails({ skus, currency }) {
  return <section className="original-block">
    <h3>SKU 明细 {skus.length > 0 && <small>{skus.length} 款</small>}</h3>
    {skus.length === 0 && <p className="original-empty">草稿中暂无 SKU。</p>}
    {skus.map(({ key, name, sku }) => {
      const rows = [
        ['货号', scalar(sku.itemNum)],
        ['供货价', withUnit(sku.price, currency)], ['库存', scalar(sku.stock)],
        ['包装长', withUnit(sku.length, 'cm')], ['包装宽', withUnit(sku.width, 'cm')], ['包装高', withUnit(sku.height, 'cm')],
        ['包装毛重', withUnit(sku.weight, 'g')], ['商品净重', withUnit(sku.netWeight, 'g')],
        ['建议售价', withUnit(sku.suggestedPrice, sku.suggestedPriceCurrencyType)],
      ].filter(([, value]) => value)
      return <article key={key} className="original-sku">
        <h4>{name}</h4>
        {rows.length ? <Fields rows={rows} /> : <p className="original-empty">此 SKU 暂无价格、库存或包装数据。</p>}
      </article>
    })}
  </section>
}

export default function OriginalContent({ draft }) {
  const id = useId()
  const [active, setActive] = useState('info')
  const [showRaw, setShowRaw] = useState(false)
  const saleAttributes = list(draft.saleAttributes)
  const modules = list(draft.goodsLayerDecorationReqs)
  const skus = resolveSkus(draft, saleAttributes)
  const images = galleryEntries(draftImages(draft, modules, saleAttributes, skus), 'original')
  const titles = [['中文标题', scalar(draft.title)], ...Object.entries(draft.multiLanguageTitleMap || {}).map(
    ([language, title]) => [languageName(language) + '标题', scalar(title)]
  )].filter(([, title]) => title)
  const description = modules.map(module => scalar(module?.content?.text)).filter(Boolean)
  const particulars = [
    ['商品货号', scalar(draft.itemNum)], ['类目 ID', scalar(draft.cid)], ['原产国或地区', scalar(draft.productOriginCountry)],
    ['原产省份', scalar(draft.productOriginProvince)],
  ].filter(([, value]) => value)

  const tabs = [
    { key: 'info', label: '商品资料' }, { key: 'images', label: '图片', count: images.length },
    { key: 'sku', label: 'SKU', count: skus.length },
  ]
  function switchTab(event, index) {
    const count = tabs.length
    const keys = { ArrowLeft: (index + count - 1) % count, ArrowRight: (index + 1) % count, Home: 0, End: count - 1 }
    if (!Object.hasOwn(keys, event.key)) return
    event.preventDefault()
    const next = keys[event.key]
    setActive(tabs[next].key)
    event.currentTarget.parentElement.children[next].focus()
  }

  return <div className="original-content">
    <div className="result-type-tabs" role="tablist" aria-label="妙手草稿内容">
      {tabs.map(({ key, label, count }, i) => <button key={key} type="button" role="tab"
        id={id + '-tab-' + key} aria-selected={active === key} aria-controls={id + '-panel-' + key}
        tabIndex={active === key ? 0 : -1} onClick={() => setActive(key)} onKeyDown={e => switchTab(e, i)}>
        {label}{count != null && <small>{count}</small>}
      </button>)}
    </div>
    {tabs.map(({ key }) => <div key={key} id={id + '-panel-' + key} role="tabpanel"
      aria-labelledby={id + '-tab-' + key} tabIndex={0} className="result-type-panel" hidden={key !== active}>
      {active === key && key === 'info' && <div className="original-info">
        <section className="original-block"><h3>商品标题</h3>
          {titles.length ? <Fields rows={titles} /> : <p className="original-empty">草稿中暂无标题。</p>}
        </section>
        {particulars.length > 0 && <section className="original-block"><h3>基本资料</h3><Fields rows={particulars} /></section>}
        <AttributeGroup title="商品属性" attributes={list(draft.attributes)} />
        <AttributeGroup title="销售属性" attributes={saleAttributes} />
        {description.length > 0 && <section className="original-block original-description">
          <h3>商品描述</h3>{description.map((line, i) => <p key={i}>{line}</p>)}
        </section>}
      </div>}
      {active === key && key === 'sku' && <SkuDetails skus={skus} currency={draft.currency} />}
      {active === key && key === 'images' && <section className="original-block original-photos">
        <h3>妙手原图 {images.length > 0 && <small>{images.length} 张</small>}</h3>
        {images.length ? <ResultGallery entries={images} title="妙手原图" /> : <p className="original-empty">草稿中暂无可预览的图片。</p>}
      </section>}
    </div>)}
    <details className="original-raw" onToggle={e => setShowRaw(e.currentTarget.open)}>
      <summary>完整草稿字段</summary>
      {showRaw && <pre className="result-return-json" tabIndex={0} aria-label="完整草稿 JSON">{JSON.stringify(draft, null, 2)}</pre>}
    </details>
  </div>
}
