// Runs as UID 10001 in a fresh offline VM. No remote CDP endpoint or host filesystem.
'use strict'
const { chromium } = require('/browser/driver/package')
const origin = 'https://workspace.invalid/'
const types = {html: 'text/html', css: 'text/css', js: 'text/javascript', txt: 'text/plain'}
const policy = [
  "sandbox allow-scripts allow-same-origin allow-modals", "default-src 'none'", "base-uri 'none'",
  "script-src 'self'", "style-src 'self' 'unsafe-inline'", "frame-src 'self'",
  "connect-src https: http:", "img-src https: http:", "form-action 'none'", "worker-src 'none'"
].join('; ')

const digest = data => require('node:crypto').createHash('sha256').update(data).digest('hex')

// Only simple named controls. Never accept selectors, coordinates, key combinations,
// credentials or a destination URL from the caller.
async function inspectControls(frame) {
  const controls = await frame.locator('button[id],input[id],select[id],textarea[id]').evaluateAll(nodes => {
    const controls = []
    for (const node of nodes) {
      if (!/^[A-Za-z][A-Za-z0-9_-]{0,39}$/.test(node.id) ||
          document.querySelectorAll('#' + node.id).length !== 1 ||
          node.form || node.closest('a,form') || node.disabled || node.readOnly ||
          node.autocomplete?.includes('password') || !node.getClientRects().length) continue
      if (!['button','text','textarea','select-one','checkbox'].includes(node.type)) continue
      controls.push({id: node.id, type: node.type})
      if (controls.length === 8) break
    }
    return controls
  })
  for (const control of controls) {
    if (!/^[A-Za-z][A-Za-z0-9_-]{0,39}$/.test(control.id)) throw Error('invalid control')
    const box = await frame.locator('#' + control.id).boundingBox()
    if (!box) throw Error('missing control')
    control.bounds = [box.x, box.y, box.width, box.height].map(Math.round)
  }
  return controls
}

async function fingerprint(pages, aria, controls) {
  const states = []
  for (const page of pages) {
    for (const frame of page.frames()) {
      const state = await frame.evaluate(() => [
        document.documentElement.outerHTML,
        Array.from(document.querySelectorAll('input,textarea,select'), node =>
          [node.value, node.checked, node.selectedIndex]),
        window.scrollX, window.scrollY
      ])
      states.push([frame.url(), digest(JSON.stringify(state))])
    }
  }
  return digest(JSON.stringify([states, aria, controls]))
}

async function guard(node, action) {
  // Have the browser check hit testing through ancestor frames before entering text.
  try {
    await node.click({trial: true, timeout: 800})
  } catch {
    return false
  }
  return node.evaluate((element, expected) => {
    const markup = document.documentElement.outerHTML
    function active() {
      const rect = element.getBoundingClientRect()
      return element.isConnected && element.id === expected.target && !element.form &&
        element.type === expected.type && !element.disabled && !element.readOnly &&
        element.contains(document.elementFromPoint(rect.x + rect.width/2, rect.y + rect.height/2)) &&
        markup === document.documentElement.outerHTML
    }
    if (!active()) return false
    if (expected.verb === 'click') {
      // Recheck after pointer-down. A handler may have changed the same node in place.
      window.addEventListener('click', e => {
        if (!active() || !element.contains(e.target)) {
          e.preventDefault()
          e.stopImmediatePropagation()
        }
      }, {capture: true, once: true})
    }
    return true
  }, {target: action.target, type: action.type, verb: action.verb})
}

async function operate(element, action) {
  // A pinned handle fails on detachment instead of resolving a replacement by name.
  switch (action.verb) {
    case 'click': return element.click({timeout: 1500})
    case 'fill': return element.fill(action.value, {timeout: 1500})
    case 'select': return element.selectOption({value: action.value}, {timeout: 1500})
    case 'press': return element.press(action.value, {timeout: 1500})
    case 'scroll': return element.scrollIntoViewIfNeeded({timeout: 1500})
    default: throw Error('unsupported operation')
  }
}

async function snapshot(selected, chosen, pages, target) {
  const body = chosen.locator('body')
  const aria = await body.ariaSnapshot()
  const controls = await inspectControls(chosen)
  const document = await fingerprint(pages, aria, controls)
  const screen = await selected.screenshot({type: 'jpeg', quality: 65, caret: 'initial'})
  if (screen.length > 65536 || target() !== chosen ||
      document !== await fingerprint(pages, await body.ariaSnapshot(), await inspectControls(chosen))) {
    throw Error('unstable or oversized observation')
  }
  return {aria, controls, document, screen}
}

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
  let view = await snapshot(selected, chosen, pages, target)
  let effect, dialog
  if (request.action) {
    const {action} = request
    const before = view.document
    const matching = view.controls.some(c => c.id === action.target && c.type === action.type)
    if (!matching || before !== action.document || digest(view.screen) !== action.screen) {
      effect = 'stale'
    } else {
      const node = await chosen.locator('#' + action.target).elementHandle()
      const dialogs = []
      const pending = []
      let acting = false
      selected.on('filechooser', () => { invalid = true })
      selected.on('dialog', dialog => {
        const ok = acting && selected.frames().length === 1 && !dialogs.length &&
          dialog.type() === 'confirm' &&
          action.confirm && dialog.message() === action.confirm
        dialogs.push(ok ? 'accepted' : 'dismissed')
        pending.push(ok ? dialog.accept() : dialog.dismiss())
      })
      const clear = action.verb === 'scroll' || await guard(node, action)
      if (!clear || dialogs.length || target() !== chosen || before !== await fingerprint(pages,
          await chosen.locator('body').ariaSnapshot(), await inspectControls(chosen))) {
        effect = 'stale'
      } else {
        const existed = view.aria.slice(0, 2000).includes(action.expected)
        acting = true
        await operate(node, action)
        acting = false
        await Promise.all(pending)
        if (!existed) {
          const until = Date.now() + 1000
          while (Date.now() < until) {
            if ((await chosen.locator('body').ariaSnapshot()).includes(action.expected)) break
            await new Promise(resolve => setTimeout(resolve, 50))
          }
        }
        view = await snapshot(selected, chosen, pages, target)
        dialog = dialogs.length > 1 ? 'multiple' : dialogs[0] || 'none'
        const dialogOK = dialog === (action.confirm ? 'accepted' : 'none')
        effect = !existed && view.aria.slice(0, 2000).includes(action.expected) && dialogOK ? 'matched' : 'unverified'
      }
    }
  }
  const {aria, screen, controls, document} = view
  const frames = selected.frames().map(f => f.url().slice(origin.length))
  if (frames.length > 12) throw Error('frame limit')
  await context.close()
  return {
    version: browser.version(), controls, document, effect, dialog, tabs: expected, frames, aria: aria.slice(0, 2000),
    messages, requests, blocked, truncated: truncated || aria.length > 2000,
    aria_truncated: aria.length > 2000,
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
