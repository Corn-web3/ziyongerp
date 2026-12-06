import React, { useEffect, useState } from 'react'
import { Icon } from './ui'
import './pagination.css'

export const PAGE_SIZE = 10

export function paginate(items, requestedPage) {
  const pages = Math.ceil(items.length / PAGE_SIZE)
  const page = Math.max(1, Math.min(requestedPage, pages))
  const start = (page - 1) * PAGE_SIZE
  return { page, pages, rows: items.slice(start, start + PAGE_SIZE) }
}

export function usePagination(items) {
  const [requested, setPage] = useState(1)
  const { page, pages, rows } = paginate(items, requested)
  // Polling can remove the last row of the current page.
  useEffect(() => {
    if (requested !== page) setPage(page)
  }, [requested, page])
  return { rows, page, pages, onChange: setPage }
}

function pageNumbers(page, pages) {
  if (pages <= 7) return Array.from({ length: pages }, (_, i) => i + 1)
  if (page <= 4) return [1, 2, 3, 4, 5, 'forward', pages]
  if (page >= pages - 3) return [1, 'back', pages - 4, pages - 3, pages - 2, pages - 1, pages]
  return [1, 'back', page - 1, page, page + 1, 'forward', pages]
}

export default function Pagination({ label, page, pages, onChange }) {
  if (!pages) return null
  return <nav className="pagination" aria-label={label + '分页'}>
    <button type="button" aria-label="上一页" disabled={page === 1} onClick={() => onChange(page - 1)}>
      <Icon name="next" className="page-prev" size={15} />
    </button>
    {pageNumbers(page, pages).map(n => {
      if (typeof n === 'number') return <button type="button" key={n} aria-label={`第 ${n} 页`}
        aria-current={page === n ? 'page' : undefined} onClick={() => { if (page !== n) onChange(n) }}>{n}</button>
      const target = n === 'back' ? Math.max(1, page - 5) : Math.min(pages, page + 5)
      const title = `跳至第 ${target} 页`
      return <button type="button" key={n} title={title} aria-label={title} onClick={() => onChange(target)}>•••</button>
    })}
    <button type="button" aria-label="下一页" disabled={page === pages} onClick={() => onChange(page + 1)}>
      <Icon name="next" size={15} />
    </button>
  </nav>
}
