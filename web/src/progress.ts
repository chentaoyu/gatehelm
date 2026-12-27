import { isClosed, type Environment, type Release } from './model'
import type { State } from './store'

interface Item {
  kind: 'task' | 'topic' | 'release' | 'run' | 'project'
  id: string
  title: string
  status: string
  at: number
  attention: boolean
}

function failureResolved(failed: Release, releases: Release[], environments: Environment[]) {
  const covered = new Set<string>()
  for (const next of releases) {
    if (next.project !== failed.project || next.env !== failed.env || next.updatedAt <= failed.updatedAt) continue
    if (next.status !== '已上线' && next.status !== '已取代') continue
    if (!next.services?.length) return true
    for (const name of next.services) covered.add(name)
  }
  // 整环境失败只能由后续整环境发布覆盖。
  if (!failed.services?.length) return false
  // 只有准备失败未改动现网。部署或退回失败时，版本一致也不能证明服务健康。
  if (failed.status === '准备失败') {
    const env = environments.find((e) => e.project === failed.project && e.id === failed.env)
    if (env?.servicesAt && env.servicesAt > failed.updatedAt && !env.servicesError) {
      for (const s of env.services ?? []) if (s.managed !== false && s.need === false) covered.add(s.name)
    }
  }
  return failed.services.every((name) => covered.has(name))
}

export function progress({ projects, events, tasks, milestones, runs, releases, environments }: State) {
  const items: Item[] = []
  const closedAt = new Map<string, number>()
  // 归档会更新任务时间。优先用平台记录的关闭时间，不把再次归档当作新进展。
  for (const e of events) {
    if (e.task && e.text.startsWith('验收通过，任务已关闭')) closedAt.set(e.task, e.time)
  }
  for (const p of projects) {
    if (!p.trusted || p.configError) items.push({ kind: 'project', id: p.id, title: p.name, at: 0, status: '配置未确认', attention: true })
  }

  const seenReleases = new Set<string>()
  const byTask = new Map<string, typeof runs>()
  const integrations = new Set(milestones.flatMap((m) => [m.integration, ...(m.integrations ?? [])].map((i) => i?.run)))
  const releaseIds = new Set(releases.map((r) => r.id))
  for (const r of [...runs].sort((a, b) => b.startedAt - a.startedAt)) {
    // 发布和集成以所属记录为准，避免再次列出失败的子流水线。
    if (integrations.has(r.id) || (r.release && releaseIds.has(r.release))) continue
    if (r.release) {
      if (seenReleases.has(r.release)) continue
      seenReleases.add(r.release)
    }
    if (r.task) {
      const history = byTask.get(r.task) ?? []
      history.push(r)
      byTask.set(r.task, history)
    } else if (!r.kind.startsWith('集成') && (r.status === '失败' || r.status === '已回退')) {
      items.push({ kind: 'run', id: r.id, title: r.kind, at: r.startedAt, status: r.status, attention: r.status === '失败' })
    }
  }

  for (const t of tasks) {
    if (t.status === 'cancelled') continue
    const base = { kind: 'task' as const, id: t.id, title: t.title }
    if (isClosed(t)) {
      items.push({ ...base, at: closedAt.get(t.id) ?? t.updatedAt, status: '已关闭', attention: false })
      continue
    }
    const lost = t.dispatches.filter((d) => d.state === 'lost' && !d.finishedAt)
    const history = byTask.get(t.id) ?? []
    const passed = history.findIndex((r) => r.status === '通过')
    const failures = history.slice(0, passed < 0 ? history.length : passed).filter((r) => r.status === '失败')
    const issues: string[] = []
    if (lost.length) issues.push(`Worker 失联 · ${lost.map((d) => d.id).join('、')}`)
    const latest = t.dispatches.reduce((a, b) => a.startedAt > b.startedAt ? a : b, t.dispatches[0])
    if (latest?.outcome === '未启动' || latest?.outcome === '未交付') issues.push(`派工 ${latest.id} ${latest.outcome}`)
    if (failures.length) issues.push(`${failures[0].id} 验证${failures.length > 1 ? `连续失败 ${failures.length} 次` : '失败'}`)
    if (t.status === 'blocked' && !issues.length) issues.push('任务阻塞')
    if (issues.length) items.push({ ...base, at: Math.max(t.updatedAt, failures[0]?.startedAt ?? 0), status: issues.join('，'), attention: true })
  }

  const activeReleases = new Set<string>()
  const releaseItems: Item[] = []
  for (const r of releases) {
    if (r.status === '已取代' || r.status === '已取消') continue
    if (r.status.endsWith('失败') && failureResolved(r, releases, environments)) continue
    const attention = r.status !== '已上线' && r.status !== '已回退'
    if (attention) activeReleases.add(r.id)
    const status = attention && !r.status.endsWith('失败')
      ? `发布未完成 · ${r.status === '待批准' ? '等待发布' : r.status}` : r.status
    releaseItems.push({ kind: 'release', id: r.id, title: `${r.env} · ${r.version}`, at: r.updatedAt, status, attention })
  }

  for (const m of milestones) {
    const current = m.integration
    const merged = [current, ...(m.integrations ?? [])].find((i) => i?.status === '已合入')
    const base = { kind: 'topic' as const, id: m.id, title: m.name }
    const pending = m.status !== 'archived' && m.deploy?.state === '已合入，待部署'
      && !m.deploy.releases.some((r) => activeReleases.has(r.id))
    if (merged || pending) {
      const status = merged ? `${merged.id} 已合入主线` : '已合入主线'
      items.push({ ...base, at: merged?.mergedAt ?? merged?.updatedAt ?? m.updatedAt ?? 0,
        status: pending ? `${status}，发布未完成` : status, attention: pending })
    }
    if (current && m.status !== 'archived' && ['合并冲突', '验证失败', '合入失败', '待合入'].includes(current.status)) {
      items.push({ ...base, at: current.updatedAt, status: `${current.id} ${current.status}`, attention: true })
    }
  }

  // 未解决的问题全部保留。每类只列最近几条，避免大量关闭记录挤掉发布进展。
  const sorted = items.concat(releaseItems).sort((a, b) => b.at - a.at)
  const counts = new Map<string, number>()
  const recent = sorted.filter((item) => {
    if (item.attention) return false
    const key = item.kind === 'topic' ? '合入' : item.status
    const n = counts.get(key) ?? 0
    counts.set(key, n + 1)
    return n < 5
  })
  return [...sorted.filter((item) => item.attention), ...recent]
}
