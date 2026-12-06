const test = require('node:test')
const assert = require('node:assert/strict')
const { setImmediate: flush } = require('node:timers/promises')

const detail = { id: 'draft', result: { titles: [] }, writeback: { status: 'failed' } }
const ok = data => Response.json(data)
const offline = () => { throw new TypeError('Failed to fetch') }

async function watch(t, responses, pollAfter) {
  const { watchProductDetail } = await import('../frontend/src/api.js')
  const results = [], errors = []
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const requests = t.mock.method(globalThis, 'fetch', async () => responses.shift()())
  const stop = watchProductDetail(detail.id, {
    onData: data => results.push(data), onError: error => errors.push(error), pollAfter,
  })
  t.after(stop)
  await flush()
  return { results, errors, requests, stop, async tick(ms) { t.mock.timers.tick(ms); await flush() } }
}

test('local detail recovers without a list change and stops reading after success', async t => {
  const { tick, results, errors, requests } = await watch(t, [
    offline, () => new Response('{"id":'), () => ok(detail),
  ])
  assert.match(errors[0], /自动重试/)
  await tick(1000)
  assert.deepEqual(results, [])
  await tick(2000)
  await tick(60000)
  assert.deepEqual(results, [detail])
  assert.equal(requests.mock.callCount(), 3)
  for (const { arguments: [url, options] } of requests.mock.calls) {
    assert.equal(url, '/api/products/draft')
    assert.equal(new Request('http://127.0.0.1' + url, options).method, 'GET')
  }
})

test('leaving a product cancels retries and ignores late replies', async t => {
  let resolve
  const pending = new Promise(done => { resolve = done })
  const { tick, results, requests, stop } = await watch(t, [offline, () => pending])
  await tick(1000)
  stop()
  resolve(ok(detail))
  await tick(60000)
  assert.deepEqual(results, [])
  assert.equal(requests.mock.callCount(), 2)
  assert.ok(requests.mock.calls[1].arguments[1].signal.aborted)
})

test('manual retry or changing product clears pending timer', async t => {
  const { tick, requests, stop } = await watch(t, [offline])
  stop()
  await tick(60000)
  assert.equal(requests.mock.callCount(), 1)
})

test('read errors for removed products do not start a retry loop', async t => {
  const { tick, requests, errors } = await watch(t, [
    () => Response.json({ error: '商品不存在' }, { status: 404 }),
  ])
  await tick(60000)
  assert.deepEqual(errors, ['商品不存在'])
  assert.equal(requests.mock.callCount(), 1)
})

test('running receipt polling survives a network interruption and stops at the stored receipt', async t => {
  const { tick, requests, results } = await watch(t, [
    () => ok({ ...detail, writeback: { status: 'running' } }), offline, () => ok(detail),
  ], row => row.writeback?.status === 'running' ? 2000 : 0)
  await tick(2000)
  await tick(1000)
  await tick(60000)
  assert.deepEqual(results.map(row => row.writeback.status), ['running', 'failed'])
  assert.equal(requests.mock.callCount(), 3)
})
