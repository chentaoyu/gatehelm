// 版本信息先读同源的 version.json（发版时由 GitHub Actions 生成），再用 GitHub Releases API 校验是否有更新的版本。
(() => {
  const REPO = 'chentaoyu/gatehelm'
  const $ = (id) => document.getElementById(id)
  // 只接受本项目仓库的下载地址
  const safe = (url) => (typeof url === 'string' && url.startsWith(`https://github.com/${REPO}/`) ? url : null)
  const parts = (tag) => /^v(\d+)\.(\d+)\.(\d+)$/.exec(tag || '')?.slice(1).map(Number)
  const newer = (a, b) => {
    const [x, y] = [parts(a), parts(b) || [0, 0, 0]]
    if (!x) return false
    const i = x.findIndex((n, k) => n !== y[k])
    return i >= 0 && x[i] > y[i]
  }
  const day = (iso) => (iso ? iso.slice(0, 10) : '')

  function renderReleases(releases) {
    if (!releases.length) return
    $('releases').replaceChildren(...releases.slice(0, 5).map((r) => {
      const box = document.createElement('article')
      box.className = 'release'
      const title = document.createElement('h3')
      title.textContent = r.tag
      const time = document.createElement('time')
      time.textContent = day(r.publishedAt)
      title.append(time)
      const notes = document.createElement('p')
      notes.className = 'notes'
      // 发版说明按纯文本显示
      notes.textContent = r.notes || '没有更新说明。'
      box.append(title, notes)
      return box
    }))
  }

  function render(info) {
    const dmg = safe(info.assets?.dmg)
    $('version').textContent = dmg ? `${info.tag} · ${day(info.publishedAt)}` : `${info.tag} · 即将发布`
    $('dmg').textContent = dmg ? `下载 macOS .dmg（${info.tag}）` : 'macOS .dmg 即将发布'
    $('dmg').href = dmg || `https://github.com/${REPO}/releases/latest`
    const chip = { aarch64: ' · Apple 芯片', x86_64: ' · Intel 芯片', universal: ' · Apple 芯片与 Intel' }[info.arch] || ''
    $('arch').textContent = `macOS 13 及以上${chip}`
    const sum = info.checksums?.dmg
    const list = safe(info.assets?.sha256)
    $('sha-row').hidden = !dmg || !(sum || list)
    if (sum) $('sha').textContent = sum
    else if (list) {
      const link = document.createElement('a')
      link.href = list
      link.textContent = '见 SHA256SUMS.txt'
      $('sha').replaceChildren(link)
    }
    renderReleases(info.releases || [])
  }

  function fromApi(all) {
    const releases = all
      .filter((r) => !r.draft && !r.prerelease && parts(r.tag_name))
      .sort((a, b) => (newer(a.tag_name, b.tag_name) ? -1 : 1))
    const top = releases[0]
    const find = (end) => top?.assets.find((a) => a.name.endsWith(end))
    const dmg = find('.dmg')
    if (!dmg) return null
    const arch = /_(aarch64|x86_64|universal)\.dmg$/.exec(dmg.name)?.[1]
    return {
      tag: top.tag_name,
      publishedAt: top.published_at,
      arch,
      assets: { dmg: dmg.browser_download_url, sha256: find('SHA256SUMS.txt')?.browser_download_url },
      checksums: { dmg: dmg.digest?.replace(/^sha256:/, '') },
      releases: releases.map((r) => ({ tag: r.tag_name, publishedAt: r.published_at, notes: r.body })),
    }
  }

  async function json(url) {
    const res = await fetch(url, { cache: 'no-cache' })
    if (!res.ok) throw new Error(`${res.status} ${url}`)
    return res.json()
  }

  async function load() {
    const local = await json('version.json').catch(() => null)
    if (local) render(local)
    // 接口限流或离线时保留上面的结果
    const live = await json(`https://api.github.com/repos/${REPO}/releases?per_page=10`).then(fromApi).catch(() => null)
    if (live && (!local?.assets?.dmg || newer(live.tag, local.tag))) render(live)
  }

  $('copy').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText($('command').textContent)
      $('copy').textContent = '已复制'
    } catch {
      getSelection().selectAllChildren($('command'))
      $('copy').textContent = '请按 ⌘C'
    }
    setTimeout(() => ($('copy').textContent = '复制'), 2000)
  })

  load()
})()
