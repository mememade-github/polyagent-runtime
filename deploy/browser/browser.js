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

// Only a static, single-document form can produce a draft. The document
// never specifies an actual recipient or supplies headers to a sender.
async function inspectForm(frame) {
  return frame.evaluate(() => {
    if (window !== window.top || document.forms.length !== 1) return
    const tags = new Set(['HTML', 'HEAD', 'TITLE', 'META', 'BODY', 'MAIN', 'FORM', 'BUTTON',
      'P', 'DIV', 'SPAN', 'H1', 'H2', 'H3', 'BR', 'LABEL', 'INPUT'])
    const attributes = new Set(['lang', 'charset', 'id', 'for', 'action', 'method', 'type',
      'name', 'value', 'required', 'pattern', 'minlength', 'maxlength', 'enctype'])
    for (const el of document.querySelectorAll('*')) {
      if (!tags.has(el.tagName) || el.getAttributeNames().some(k => !attributes.has(k))) return
    }
    const form = document.forms[0]
    if (form.getAttribute('action') !== '/submit' || form.method !== 'post' ||
        form.enctype !== 'application/x-www-form-urlencoded' || form.target ||
        form.hasAttribute('accept-charset') || form.noValidate) return
    const nodes = [...form.elements]
    const button = nodes.pop()
    if (document.querySelectorAll('input,button').length !== nodes.length + 1 ||
        !button || button.tagName !== 'BUTTON' || button.type !== 'submit' || button.name ||
        !/^[A-Za-z][A-Za-z0-9_-]{0,39}$/.test(button.id) ||
        document.querySelectorAll('#' + button.id).length !== 1 ||
        nodes.length < 1 || nodes.length > 6) return
    for (const n of [...nodes, button]) {
      const r = n.getBoundingClientRect()
      if (!form.contains(n) || n.matches(':disabled') || n.closest('a,[hidden],[inert]') ||
          !n.checkVisibility() || r.x < 0 || r.y < 0 || r.right > innerWidth ||
          r.bottom > innerHeight || !n.contains(document.elementFromPoint(r.x+r.width/2, r.y+r.height/2))) return
    }
    const fields = []
    for (const n of nodes) {
      if (n.tagName !== 'INPUT' || n.type !== 'text' || n.autocomplete ||
          !/^[a-z][a-z0-9_]{0,31}$/.test(n.name) || fields.some(f => f.name === n.name) ||
          !/^[A-Za-z0-9가-힣 ._-]{1,80}$/.test(n.value) || !n.value.trim()) return
      fields.push({name:n.name, value:n.value})
    }
    return {id: button.id, type: 'submit', fields}
  })
}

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
  const form = await inspectForm(frame)
  if (form && controls.length < 8) controls.push(form)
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
      return element.isConnected && element.id === expected.target &&
        (expected.verb === 'prepare' ? !!element.form : !element.form) &&
        element.type === expected.type && !element.disabled && !element.readOnly &&
        element.contains(document.elementFromPoint(rect.x + rect.width/2, rect.y + rect.height/2)) &&
        markup === document.documentElement.outerHTML
    }
    if (!active()) return false
    if (expected.verb === 'click' || expected.verb === 'prepare') {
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
    case 'prepare':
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
  const preparing = request.action?.verb === 'prepare'
  const csp = preparing
    ? "sandbox allow-same-origin allow-forms; default-src 'none'; base-uri 'none'; form-action 'self'"
    : policy
  let capture, post_sha256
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
    if (capture && req.isNavigationRequest() && !req.redirectedFrom() &&
        req.method() === 'POST' && url === origin + 'submit' && req.frame() === capture.frame &&
        req.headers()['content-type'] === 'application/x-www-form-urlencoded') {
      capture.posts.push(digest(req.postDataBuffer() || Buffer.alloc(0)))
      add(requests, 'intercepted POST /submit')
      return route.fulfill({status: 204})
    }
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
      headers: {'Content-Security-Policy': csp, 'X-Content-Type-Options': 'nosniff'}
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
        if (preparing) capture = {frame: chosen, posts: []}
        await operate(node, action)
        acting = false
        await Promise.all(pending)
        if (!preparing && !existed) {
          const until = Date.now() + 1000
          while (Date.now() < until) {
            if ((await chosen.locator('body').ariaSnapshot()).includes(action.expected)) break
            await new Promise(resolve => setTimeout(resolve, 50))
          }
        }
        view = await snapshot(selected, chosen, pages, target)
        dialog = dialogs.length > 1 ? 'multiple' : dialogs[0] || 'none'
        const dialogOK = dialog === (action.confirm ? 'accepted' : 'none')
        if (preparing) {
          const [hash] = capture.posts
          effect = capture.posts.length === 1 && hash === action.body_sha256 &&
            dialogOK && !blocked ? 'prepared' : 'unverified'
          if (effect === 'prepared') post_sha256 = hash
          capture = undefined
        } else {
          effect = !existed && view.aria.slice(0, 2000).includes(action.expected) && dialogOK ? 'matched' : 'unverified'
        }
      }
    }
  }
  const {aria, screen, controls, document} = view
  const frames = selected.frames().map(f => f.url().slice(origin.length))
  if (frames.length > 12) throw Error('frame limit')
  await context.close()
  return {
    version: browser.version(), controls, document, effect, dialog, post_sha256, tabs: expected, frames, aria: aria.slice(0, 2000),
    messages, requests, blocked, truncated: truncated || aria.length > 2000,
    aria_truncated: aria.length > 2000,
    jpeg: screen.toString('base64')
  }
}

// Follow only literal, approved links in static synthetic documents. Every selected
// file is in memory. The browser never receives a host path or a remote fallback.
async function collect(browser, files, {pages, query, download}) {
  const context = await browser.newContext({
    javaScriptEnabled: false, serviceWorkers: 'block', acceptDownloads: !!download
  })
  context.setDefaultTimeout(2000)
  let expected, unexpected = false
  const requests = []
  await context.route('**/*', async route => {
    const req = route.request()
    if (!expected || req.url() !== origin + expected || req.method() !== 'GET' ||
        req.redirectedFrom() || (!req.isNavigationRequest() && expected !== download)) {
      unexpected = true
      return route.abort('blockedbyclient')
    }
    const name = expected
    expected = null
    requests.push(name)
    return route.fulfill({
      body: Buffer.from(files[name]),
      contentType: name === download ? 'text/plain; charset=utf-8' : 'text/html; charset=utf-8',
      headers: {
        ...(name === download ? {'Content-Disposition': 'attachment; filename="' + name + '"'} : {}),
        'Content-Security-Policy': "sandbox allow-downloads allow-same-origin; default-src 'none'; base-uri 'none'; form-action 'none'",
        'X-Content-Type-Options': 'nosniff'
      }
    })
  })
  const page = await context.newPage()
  page.on('popup', () => { unexpected = true })
  const queue = [pages[0]]
  const sources = [], hits = []
  let omitted = 0, excluded = 0, selected
  for (const path of queue) {
    expected = path
    const response = await page.goto(origin + path)
    if (expected || !response?.ok() || page.url() !== origin + path || page.frames().length !== 1 ||
        digest(await response.body()) !== digest(files[path])) throw Error('source mismatch')
    const doc = await page.evaluate(({query, download}) => {
      const tags = new Set('HTML HEAD TITLE META BODY P MAIN DIV SPAN ARTICLE SECTION NAV FOOTER HEADER H1 H2 H3 A UL OL LI TABLE THEAD TBODY TR TH TD BR B I EM STRONG'.split(' '))
      const attrs = new Set(['lang', 'charset', 'href', 'download', 'id'])
      for (const el of document.querySelectorAll('*')) {
        if (!tags.has(el.tagName) || el.getAttributeNames().some(k => !attrs.has(k))) throw Error('active content')
      }
      const links = []
      let index = -1, excluded = 0
      const anchors = [...document.querySelectorAll('a')]
      if (anchors.length > 64) throw Error('link limit')
      anchors.forEach((node, i) => {
        const path = node.getAttribute('href')
        if (!node.checkVisibility() || !node.innerText.trim() || !path ||
            node.href !== location.origin + '/' + path) {
          excluded++
        } else if (node.hasAttribute('download')) {
          if (!download || path !== download || node.download !== download) excluded++
          else if (index !== -1) throw Error('ambiguous download')
          else index = i
        } else links.push(path)
      })
      const matches = []
      let count = 0
      const blocks = document.querySelectorAll('h1,h2,h3,p,li,tr')
      blocks.forEach((block, position) => {
        if (!block.checkVisibility()) return
        const line = block.innerText.trim()
        const start = line.indexOf(query)
        if (start === -1) return
        count++
        if (matches.length < 8) {
          const snippet = Array.from(line.slice(start)).slice(0, 160).join('')
          matches.push({position, tag: block.localName, snippet})
        }
      })
      return {title: Array.from(document.title).slice(0, 80).join(''), matches, count, links, index, excluded}
    }, {query, download})
    const links = []
    for (const link of doc.links) {
      if (!pages.includes(link)) { excluded++; continue }
      if (!links.includes(link)) links.push(link)
      if (!queue.includes(link)) queue.push(link)
    }
    excluded += doc.excluded
    sources.push({path, title: doc.title, links, sha256: digest(files[path]),
      bytes: Buffer.byteLength(files[path]), count: doc.count})
    const shown = doc.matches.slice(0, 8 - hits.length)
    omitted += doc.count - shown.length
    hits.push(...shown.map(hit => ({path, ...hit})))
    if (doc.index !== -1) {
      if (selected) throw Error('multiple download targets')
      selected = {path, index: doc.index}
    }
  }
  let artifact
  if (download) {
    if (!selected) throw Error('missing download')
    if (page.url() !== origin + selected.path) {
      expected = selected.path
      await page.goto(origin + selected.path)
      if (expected || page.url() !== origin + selected.path) throw Error('missing source')
    }
    const link = page.locator('a').nth(selected.index)
    if (await link.getAttribute('download') !== download || await link.getAttribute('href') !== download)
      throw Error('target changed')
    expected = download
    // A Chromium anchor download can bypass route interception. Use a routed
    // navigation to the verified URI and an attachment response instead.
    const [transfer] = await Promise.all([
      page.waitForEvent('download'),
      page.goto(origin + download).catch(error => {
        if (!error.message.includes('Download is starting')) throw error
      })
    ])
    if (transfer.url() !== origin + download || transfer.suggestedFilename() !== download)
      throw Error('file mismatch')
    let size = 0
    const blocks = []
    for await (const part of await transfer.createReadStream()) {
      size += part.length
      if (size > 49152) throw Error('oversized download')
      blocks.push(part)
    }
    const bytes = Buffer.concat(blocks)
    if (expected || await transfer.failure() || !bytes.equals(Buffer.from(files[download])))
      throw Error('incomplete download')
    artifact = {data: bytes.toString('base64'), sha256: digest(bytes), bytes: size}
  }
  await context.close()
  if (unexpected) throw Error('unexpected request')
  return {version: browser.version(), sources, hits, omitted, excluded, requests,
    downloaded_from: selected?.path || '', artifact}
}

// Confirm a single static file control in a fresh guest. Capture the native multipart
// POST locally. A broker needs a separate, later owner decision to receive the file.
async function prepareUpload(browser, files, {page: source, name, target}) {
  const context = await browser.newContext({
    javaScriptEnabled: false, serviceWorkers: 'block', acceptDownloads: false,
    viewport: {width: 800, height: 480}
  })
  context.setDefaultTimeout(2000)
  const page = await context.newPage()
  let unexpected = false, opened = false, active = false, upload
  const bytes = Buffer.from(files[name])
  const path = origin + source
  await context.route('**/*', async route => {
    const req = route.request()
    if (req.isNavigationRequest() && req.frame() === page.mainFrame() && !req.redirectedFrom()) {
      if (!opened && req.url() === path && req.method() === 'GET') {
        opened = true
        return route.fulfill({body: files[source], contentType:'text/html; charset=utf-8', headers:{
          'Content-Security-Policy': "sandbox allow-same-origin allow-forms; default-src 'none'; base-uri 'none'; form-action 'self'",
          'X-Content-Type-Options': 'nosniff'
        }})
      }
      if (active && !upload && req.url() === origin+'upload' && req.method() === 'POST') {
        const type = req.headers()['content-type']
        const m = /^multipart\/form-data; boundary=([a-zA-Z0-9-]{16,70})$/.exec(type)
        const body = req.postDataBuffer()
        if (m && body && !bytes.includes(m[1])) {
          const expected = Buffer.concat([
            Buffer.from('--'+m[1]+'\r\nContent-Disposition: form-data; name="file"; filename="'+name+'"\r\nContent-Type: text/plain\r\n\r\n'),
            bytes, Buffer.from('\r\n--'+m[1]+'--\r\n')
          ])
          if (body.equals(expected)) {
            upload = {sha256: digest(bytes), bytes: bytes.length, boundary: m[1], multipart_sha256: digest(body)}
            return route.fulfill({status:204})
          }
        }
      }
    }
    unexpected = true
    return route.abort('blockedbyclient')
  })
  const response = await page.goto(path)
  if (!opened || !response?.ok() || digest(await response.body()) !== digest(files[source]))
    throw Error('missing source')
  const inspect = () => page.evaluate(target => {
    const tags = new Set(['HTML','HEAD','TITLE','META','BODY','MAIN','FORM','P','H1','LABEL','INPUT','BUTTON'])
    const attrs = new Set(['lang','charset','id','for','action','method','type','name','enctype'])
    for (const el of document.querySelectorAll('*')) {
      if (!tags.has(el.tagName) || el.getAttributeNames().some(k => !attrs.has(k))) return false
    }
    if (document.forms.length !== 1 || document.querySelectorAll('input,button').length !== 2 ||
        document.querySelectorAll('#'+target).length !== 1) return false
    const form = document.forms[0]
    const [file, submit] = form.elements
    if (form.getAttribute('action') !== '/upload' || form.method !== 'post' ||
        form.enctype !== 'multipart/form-data' || form.elements.length !== 2 ||
        file?.tagName !== 'INPUT' || file.type !== 'file' || file.name !== 'file' ||
        submit?.tagName !== 'BUTTON' || submit.id !== target || submit.type !== 'submit' ||
        submit.name || !submit.innerText.trim()) return false
    for (const node of [file, submit]) {
      const box = node.getBoundingClientRect()
      if (!form.contains(node) || !node.checkVisibility() || node.matches(':disabled') ||
          box.left < 0 || box.top < 0 || box.right > innerWidth || box.bottom > innerHeight ||
          !node.contains(document.elementFromPoint(box.x+box.width/2,box.y+box.height/2))) return false
    }
    return true
  }, target)
  if (unexpected || !await inspect()) throw Error('invalid upload form')
  await page.locator('input').setInputFiles({name, mimeType:'text/plain', buffer:bytes})
  if (unexpected || !await inspect() || page.url() !== path) throw Error('form changed')
  active = true
  await page.locator('button').click()
  active = false
  await context.close()
  if (!upload || unexpected) throw Error('upload unconfirmed')
  return {version:browser.version(), upload}
}

async function main() {
  let input = ''
  for await (const chunk of process.stdin) input += chunk
  const browser = await chromium.launch({
    executablePath: '/browser/chrome/chrome-headless-shell', args: ['--disable-gpu'], timeout: 7500
  })
  try {
    if (browser.version() !== '160.0.8195.19') throw Error('unexpected version')
    const job = JSON.parse(input)
    const result = job.browser.upload
      ? await prepareUpload(browser, job.files, job.browser.upload)
      : job.browser.collection
      ? await collect(browser, job.files, job.browser.collection)
      : await observe(browser, job)
    process.stdout.write(JSON.stringify(result))
  } finally {
    await browser.close()
  }
}
main().catch(() => { process.exitCode = 1 })
