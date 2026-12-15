// Runs as UID 10001 in a fresh offline VM. No remote CDP endpoint or host filesystem.
'use strict'
const { chromium } = require('/browser/driver/package')
const origin = 'https://workspace.invalid/'
const types = {html: 'text/html', css: 'text/css', js: 'text/javascript', txt: 'text/plain'}
const policy = [
  "sandbox allow-scripts allow-same-origin", "default-src 'none'", "base-uri 'none'",
  "script-src 'self'", "style-src 'self' 'unsafe-inline'", "frame-src 'self'",
  "connect-src https: http:", "img-src https: http:", "form-action 'none'", "worker-src 'none'"
].join('; ')

async function observe(browser, {files, browser: request}) {
  const {tabs, tab, visit, back, frame} = request
  const documents = new Map(Object.entries(files).map(([path, text]) => [origin + path, text]))
  const context = await browser.newContext({
    serviceWorkers: 'block', acceptDownloads: false, viewport: {width: 800, height: 480}
  })
  context.setDefaultTimeout(2000)
  const messages = [], requests = [], pages = []
  let blocked = 0, truncated = false, invalid = false
  const add = (list, value) => {
    if (list.length >= 8) { truncated = true; return }
    list.push(value.slice(0, 100))
    if (value.length > 100) truncated = true
  }
  const allowed = url => documents.has(url) && url.endsWith('.html')
  context.on('console', m => add(messages, m.type() + ' ' + m.text()))
  context.on('weberror', e => add(messages, 'error ' + e.error().message))
  context.on('page', p => {
    p.on('framenavigated', f => { if (!allowed(f.url())) invalid = true })
    p.on('download', () => { invalid = true })
    p.on('popup', () => { invalid = true })
  })
  // No network fallback, even on a miss. Never echo an arbitrary destination.
  await context.routeWebSocket('**/*', ws => {
    blocked++
    add(requests, 'blocked websocket')
    return ws.close()
  })
  await context.route('**/*', async route => {
    const req = route.request(), url = req.url()
    const path = url.slice(origin.length)
    if (!documents.has(url) || req.method() !== 'GET' || req.redirectedFrom() ||
        (req.isNavigationRequest() && !allowed(url))) {
      blocked++
      add(requests, 'blocked ' + req.resourceType())
      return route.abort('blockedbyclient')
    }
    add(requests, 'local ' + path)
    await route.fulfill({
      body: documents.get(url),
      contentType: types[path.split('.').pop()] + '; charset=utf-8',
      headers: {'Content-Security-Policy': policy, 'X-Content-Type-Options': 'nosniff'}
    })
  })
  for (const path of tabs) {
    const page = await context.newPage()
    pages.push(page)
    await page.goto(origin + path)
  }
  const selected = pages[tab]
  await selected.bringToFront()
  if (visit) await selected.goto(origin + visit)
  if (back) await selected.goBack()
  const expected = tabs.map((path, i) => i === tab && visit && !back ? visit : path)
  function target() {
    if (invalid || pages.length !== context.pages().length ||
        pages.some((p, i) => p.url() !== origin + expected[i] ||
          p.frames().some(f => !allowed(f.url())))) throw Error('unexpected navigation')
    if (!frame) return selected.mainFrame()
    const matches = selected.frames().filter(f => f.parentFrame() && f.url() === origin + frame)
    if (matches.length !== 1) throw Error('ambiguous frame')
    return matches[0]
  }
  const chosen = target()
  const body = chosen.locator('body')
  const aria = await body.ariaSnapshot()
  const screen = await selected.screenshot({type: 'jpeg', quality: 65})
  if (screen.length > 65536 || target() !== chosen || aria !== await body.ariaSnapshot()) {
    throw Error('unstable or oversized observation')
  }
  const frames = selected.frames().map(f => f.url().slice(origin.length))
  if (frames.length > 12) throw Error('frame limit')
  await context.close()
  return {
    version: browser.version(), tabs: expected, frames, aria: aria.slice(0, 2000),
    messages, requests, blocked, truncated: truncated || aria.length > 2000,
    jpeg: screen.toString('base64')
  }
}

async function main() {
  let input = ''
  for await (const chunk of process.stdin) input += chunk
  const browser = await chromium.launch({
    executablePath: '/browser/chrome/chrome-headless-shell', args: ['--disable-gpu'], timeout: 7500
  })
  try {
    if (browser.version() !== '160.0.8195.19') throw Error('unexpected version')
    const result = await observe(browser, JSON.parse(input))
    process.stdout.write(JSON.stringify(result))
  } finally {
    await browser.close()
  }
}
main().catch(() => { process.exitCode = 1 })
