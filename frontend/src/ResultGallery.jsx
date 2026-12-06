import React, { useEffect, useRef, useState } from 'react'
import { Icon } from './ui'

export function Picture({ item, fullSize = false }) {
  const [failed, setFailed] = useState(false)
  if (failed) {
    return <span className="picture-error" role="img" aria-label={item.label + '加载失败'}>
      <Icon name="image" size={22} /><span>图片加载失败</span>
    </span>
  }
  return <img src={item.url} alt={item.label} referrerPolicy="no-referrer"
    loading={fullSize ? 'eager' : 'lazy'} onError={() => setFailed(true)} />
}

export function ImageViewer({ entries, initialIndex, onClose, compare = false }) {
  const dialog = useRef(null)
  const [position, setPosition] = useState(initialIndex)
  const index = Math.min(position, entries.length - 1)
  const item = entries[index]
  useEffect(() => {
    const el = dialog.current
    el.showModal()
    return () => el.close()
  }, [])

  function move(offset) {
    setPosition((index + offset + entries.length) % entries.length)
  }

  return <dialog ref={dialog} className={'image-viewer' + (compare ? ' image-compare' : '')} aria-label={compare ? '图片对比' : '大图预览'}
    onCancel={e => { e.preventDefault(); e.stopPropagation(); onClose() }}
    onClick={e => { e.stopPropagation(); if (e.target === dialog.current) onClose() }}
    onKeyDown={e => {
      if (!compare && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
        e.preventDefault()
        move(e.key === 'ArrowLeft' ? -1 : 1)
      }
    }}>
    <div className="viewer-body">
      <header className="viewer-head"><div><strong>{compare ? '图片对比' : item.label}</strong><small>{[item.sku, item.status].filter(Boolean).join(' · ')}</small></div>
        <button className="icon-btn" type="button" aria-label="关闭大图" autoFocus onClick={onClose}><Icon name="close" /></button>
      </header>
      {compare ? <div className="compare-columns">{entries.map(entry => <figure key={entry.url}>
        <figcaption>{entry.label}</figcaption>
        <a className="viewer-canvas" href={entry.url} target="_blank" rel="noopener noreferrer">
          <Picture item={entry} fullSize />
        </a>
      </figure>)}</div> : <div className="viewer-canvas"><Picture key={item.url} item={item} fullSize /></div>}
      {compare ? <footer className="viewer-footer">点按图片可打开大图</footer> : <footer className="viewer-footer">
        <a href={item.url} target="_blank" rel="noopener noreferrer">打开图片源文件</a>
        <div className="viewer-controls">
          {entries.length > 1 && <button type="button" className="icon-btn prev-image" aria-label="上一张图片" onClick={() => move(-1)}><Icon name="next" /></button>}
          <span aria-live="polite">{index + 1} / {entries.length}</span>
          {entries.length > 1 && <button type="button" className="icon-btn" aria-label="下一张图片" onClick={() => move(1)}><Icon name="next" /></button>}
        </div>
      </footer>}
    </div>
  </dialog>
}

export function galleryEntries(images, field, kind = field === 'candidate' ? '候选图' : '原图') {
  const entries = []
  for (const image of images) {
    const url = image[field]
    if (typeof url !== 'string' || !/^https?:\/\//i.test(url)) continue
    if (field === 'candidate' && url === image.original) continue
    entries.push({ url, kind, original: image.original, role: image.role, sku: image.sku, status: image.status,
      label: [image.role, kind].filter(Boolean).join(' · ') })
  }
  return entries
}

export function FailedEdits({ images }) {
  return <section className="detail-section" aria-label="去字未通过">
    <h3>去字未通过 <small className="section-count">{images.length} 张</small></h3>
    <ul className="review-list">{images.map(({ original, role, erase_failure: failure }, i) =>
      <li key={original || i}><strong>{role || '商品图'}</strong>
        {failure.remaining_text ? <> · 残留文字「{failure.remaining_text}」</> : failure.reason && <> · {failure.reason}</>}
        {original && <>　<a href={original} target="_blank" rel="noopener noreferrer">查看原图</a></>}
        {failure.image && <>　<a href={failure.image} target="_blank" rel="noopener noreferrer">查看末次修图</a></>}
      </li>)}</ul>
  </section>
}

export default function ResultGallery({ entries, title, summary }) {
  const [selected, setSelected] = useState(null)
  return <section className="detail-section" aria-label={title}>
    <h3>{title} {entries.length > 0 && <small className="section-count">{summary || (entries.length + ' 张')}</small>}</h3>
    <div className="preview-gallery">
      {entries.map((item, i) => <button key={i + item.url} type="button" className="picture-tile"
        aria-label={'放大第 ' + (i + 1) + ' 张图片，' + item.label} onClick={() => setSelected(i)}>
        <span className="picture-frame"><Picture item={item} /></span>
        <span className="picture-caption"><span>{item.role || '商品图'}</span><small className={item.kind === '候选图' ? 'candidate' : ''}>{item.kind}</small></span>
      </button>)}
    </div>
    {selected !== null && entries.length > 0 &&
      <ImageViewer entries={entries} initialIndex={selected} onClose={() => setSelected(null)} />}
  </section>
}
