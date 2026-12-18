// SPDX-License-Identifier: AGPL-3.0-only
// The example plugin's page. DirHive imports this module and calls mount(element, host).
// host: { api, locale, user, locations, notify(text, kind), followJob(id, onUpdate) }.
// Build the page with DOM calls and textContent (never innerHTML with data from the server).

const words = {
  en: { title: 'File types', location: 'Location', make: 'Make report', none: 'No report yet.',
        type: 'Type', files: 'Files', size: 'Size', made: 'Report from', changes: 'Latest changes',
        noChanges: 'Nothing has changed since the plugin was enabled.', working: 'Counting…' },
  zh: { title: '文件类型', location: '存储位置', make: '生成统计', none: '还没有统计。',
        type: '类型', files: '文件数', size: '大小', made: '统计时间', changes: '最近的变化',
        noChanges: '启用插件以来没有变化。', working: '正在统计…' },
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag)
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'text') node.textContent = v
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v)
    else node.setAttribute(k, v)
  }
  node.append(...children.filter(Boolean))
  return node
}

function size(n) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++ }
  return `${i ? n.toFixed(1) : n} ${units[i]}`
}

export function mount(root, host) {
  const w = words[host.locale] ?? words.en
  let stopJob = null
  let locationId = host.locations[0]?.id
  const select = el('select', { class: 'select', style: 'width:auto', 'aria-label': w.location })
  for (const loc of host.locations) select.append(el('option', { value: String(loc.id), text: loc.name }))
  const button = el('button', { class: 'btn btn-primary', text: w.make })
  const report = el('div')
  const changes = el('div')

  async function load() {
    if (!locationId) return
    const latest = await host.api.get('/plugins/example/reports/latest', { location_id: locationId })
    report.replaceChildren()
    if (!latest.report) {
      report.append(el('p', { class: 'muted', text: w.none }))
    } else {
      const body = el('tbody')
      for (const r of latest.report.rows) {
        body.append(el('tr', {}, el('td', { text: r.ext ? `.${r.ext}` : '—' }),
          el('td', { class: 'num', text: String(r.files) }), el('td', { class: 'num', text: size(r.bytes) })))
      }
      report.append(
        el('p', { class: 'muted', text: `${w.made} ${new Date(latest.report.created_at).toLocaleString()}` }),
        el('div', { class: 'table-wrap' }, el('table', { class: 'table' },
          el('thead', {}, el('tr', {}, el('th', { text: w.type }), el('th', { class: 'num', text: w.files }),
            el('th', { class: 'num', text: w.size }))), body)))
    }
    const recent = await host.api.get('/plugins/example/changes', { location_id: locationId })
    changes.replaceChildren(el('h2', { class: 'section-title', text: w.changes }))
    if (!recent.items.length) changes.append(el('p', { class: 'muted', text: w.noChanges }))
    for (const c of recent.items) {
      changes.append(el('div', { class: 'muted', style: 'font-size:13px;padding:3px 0' },
        el('span', { class: 'badge', text: c.event }), ' ', el('span', { text: c.path })))
    }
  }

  select.addEventListener('change', () => { locationId = Number(select.value); void load() })
  button.addEventListener('click', async () => {
    button.disabled = true
    button.textContent = w.working
    try {
      const job = await host.api.post('/plugins/example/reports', { location_id: locationId })
      stopJob = host.followJob(job.id, (update) => {
        if (['succeeded', 'failed', 'cancelled'].includes(update.state)) {
          button.disabled = false
          button.textContent = w.make
          void load()
        }
      })
    } catch (e) {
      host.notify(String(e.message ?? e), 'error')
      button.disabled = false
      button.textContent = w.make
    }
  })

  root.replaceChildren(
    el('header', { class: 'topbar' }, el('h1', { class: 'grow', text: w.title }), select, button),
    el('section', { class: 'content stack' }, report, changes),
  )
  void load()
  return () => stopJob?.()
}
