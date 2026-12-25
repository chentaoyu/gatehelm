import { describe, expect, it } from 'vitest'
import { buildDeployFactoryGraph, type FactoryNodeSpec } from '../src/deploy-graph'
import type { Environment, Release, Service } from '../src/model'

const svc = (name: string, patch: Partial<Service> = {}): Service => ({
  name, managed: true, state: '正常', version: '3643011', commit: '3643011', image: `app/${name}:3643011`,
  ready: '1/1', need: false, behind: 0, ...patch,
})

const env: Environment = {
  id: 'xunyan/prod', project: 'xunyan', name: '本机 K8s', production: true, url: 'http://127.0.0.1:8794',
  version: '20261225-XY-T1-c916cbf', commit: 'c916cbf', deployedAt: 1000, health: '正常', head: 'c916cbf',
  services: [
    svc('api', { version: 'c916cbf', commit: 'c916cbf' }),
    svc('display-web', { behind: 2, need: true }),
    svc('pdf-worker'),
    svc('sync-worker', { drift: ['NEWS_FLAG'] , need: true }),
    svc('research-worker'),
    svc('pdf-core'),
    svc('pdf-gateway'),
    svc('console-web'),
    svc('mainline-publisher'),
    svc('数据库', { managed: false, version: 'pg16', ready: 'healthy' }),
    svc('Caddy 容器', { managed: false, version: '2.8', ready: 'healthy' }),
  ],
}

const BUS = ['src->build', 'build->gate', 'gate->rollout', 'rollout->smoke', 'smoke->rollback', 'rollout->fleet']

/** 迅研实况：9 个托管服务 + 5 个第三方基建 */
const fullEnv: Environment = {
  ...env,
  services: [...env.services!, ...['Redis', 'MinIO', '缓存'].map((name) => svc(name, { managed: false }))],
}
const six = ['api', 'display-web', 'pdf-worker', 'sync-worker', 'research-worker', 'pdf-core']
const release = (patch: Partial<Release> = {}): Release => ({
  id: 'REL-20', project: 'xunyan', env: 'xunyan/prod', version: 'v4', commit: 'c916cbf',
  tasks: [], status: '部署中', checks: [], updatedAt: 7000, services: six, ...patch,
})

const overlaps = (a: FactoryNodeSpec, b: FactoryNodeSpec, ah = a.h ?? 102, bh = b.h ?? 102) =>
  a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + bh && b.y < a.y + ah

describe('分层泳道与分组总轨', () => {
  it('9 托管 + 5 基建、6 项发布中：全图只有 6 条边，服务卡片不连线，目标服务高亮', () => {
    const g = buildDeployFactoryGraph(fullEnv, [release()], [])
    expect(g.summary).toMatchObject({ managed: 9, infra: 5, updating: 6 })
    expect(g.edges.map((e) => e.id)).toEqual(BUS)
    expect(g.edges.some((e) => /^(svc|infra):/.test(e.source) || /^(svc|infra):/.test(e.target))).toBe(false)
    expect(g.edges.find((e) => e.id === 'rollout->fleet')).toMatchObject({
      source: 'st:rollout', sourceHandle: 'out-bottom', target: 'zone:fleet', targetHandle: 'in-top', active: true, animated: true,
    })
    expect(g.nodes.filter((n) => n.targeted).map((n) => n.serviceName)).toEqual(six)
    expect(g.nodes.find((n) => n.id === 'st:rollout')).toMatchObject({ state: 'run', sub: '更新 6 项服务' })
  })

  it('单轨同一水平，机房与基建框对齐单轨中轴、精确包裹各自卡片且互不重叠', () => {
    const g = buildDeployFactoryGraph(fullEnv, [release()], [])
    const node = (id: string) => g.nodes.find((n) => n.id === id)!
    const rail = g.nodes.filter((n) => n.id.startsWith('st:'))
    expect(rail.map((n) => n.id)).toEqual(['st:source', 'st:build', 'st:gate', 'st:rollout', 'st:smoke', 'st:rollback'])
    expect(new Set(rail.map((n) => `${n.y},${n.w}`)).size).toBe(1)
    for (let i = 1; i < rail.length; i++) expect(rail[i].x).toBeGreaterThan(rail[i - 1].x + rail[i - 1].w)

    const fleet = node('zone:fleet')
    const infra = node('zone:infra')
    const left = rail[0].x, right = rail[5].x + rail[5].w
    for (const zone of [fleet, infra]) {
      expect(zone.x + zone.w / 2).toBe((left + right) / 2)
      expect(zone.x).toBeGreaterThanOrEqual(left)
      expect(zone.x + zone.w).toBeLessThanOrEqual(right)
    }
    expect(infra.y - (fleet.y + fleet.h!)).toBe(20)
    for (const [zone, kind] of [[fleet, 'service'], [infra, 'infra']] as const) {
      const cards = g.nodes.filter((n) => n.kind === kind)
      for (const c of cards) {
        expect(c.x).toBeGreaterThanOrEqual(zone.x + 16)
        expect(c.x + c.w).toBeLessThanOrEqual(zone.x + zone.w - 16)
        expect(c.y).toBeGreaterThanOrEqual(zone.y + 36)
        expect(c.y + 102).toBeLessThanOrEqual(zone.y + zone.h! - 16)
        expect(cards.some((o) => o !== c && overlaps(c, o))).toBe(false)
      }
    }
  })

  it('1、9、20 个托管服务边数恒为 6', () => {
    for (const n of [1, 9, 20]) {
      const services = Array.from({ length: n }, (_, i) => svc(`s${i}`, { need: true, behind: 1 }))
      const g = buildDeployFactoryGraph({ ...env, services }, [], [])
      expect(g.edges.map((e) => e.id)).toEqual(BUS)
      expect(g.nodes.filter((x) => x.kind === 'service')).toHaveLength(n)
      expect(g.nodes.some((x) => x.id === 'zone:infra')).toBe(false)
    }
  })

  it('待批准时只标记目标服务，现网连线不点亮', () => {
    const g = buildDeployFactoryGraph(fullEnv, [release({ status: '待批准' })], [])
    expect(g.nodes.filter((n) => n.targeted)).toHaveLength(6)
    expect(g.nodes.find((n) => n.id === 'svc:display-web')!.badge).toBe('本次目标 · 落后 2 提交')
    expect(g.nodes.find((n) => n.id === 'svc:console-web')!.targeted).toBe(false)
    expect(g.nodes.find((n) => n.id === 'st:rollout')!.state).toBe('wait')
    expect(g.edges.find((e) => e.id === 'rollout->fleet')!.active).toBe(false)
  })

  it('ROLLOUT 工位随发布状态变化', () => {
    for (const [status, state] of [
      ['准备中', 'wait'], ['待批准', 'wait'], ['准备失败', 'wait'], ['部署中', 'run'], ['观察中', 'run'],
      ['已上线', 'ok'], ['已取代', 'ok'], ['已回退', 'warn'], ['退回中', 'warn'], ['部署失败', 'bad'], ['退回失败', 'bad'],
    ] as const) {
      const g = buildDeployFactoryGraph(env, [release({ status })], [])
      expect(g.nodes.find((n) => n.id === 'st:rollout')!.state, status).toBe(state)
    }
    expect(buildDeployFactoryGraph(env, [], []).nodes.find((n) => n.id === 'st:rollout')!.state).toBe('wait')
    const clean = buildDeployFactoryGraph({ ...env, services: [svc('api'), svc('web')] }, [], [])
    expect(clean.nodes.find((n) => n.id === 'st:rollout')!.sub).toBe('全部 2 项最新')
  })
})

describe('Railway 式 2D 部署产线画布拓扑派生', () => {
  it('正确布局 9 个托管服务（4 列无重叠）与 2 个只读基建，并统计健康与落后数', () => {
    const g = buildDeployFactoryGraph(env, [], [])
    expect(g.summary).toEqual({ managed: 9, healthy: 7, updating: 0, behind: 2, abnormal: 0, infra: 2 })
    const coords = new Set(g.nodes.map((n) => `${n.x},${n.y}`))
    expect(coords.size).toBe(g.nodes.length)
    expect(g.nodes.find((n) => n.id === 'svc:display-web')!.badge).toBe('落后 2 提交')
    expect(g.nodes.find((n) => n.id === 'svc:sync-worker')!.badge).toBe('1 开关漂移')
    expect(g.nodes.find((n) => n.id === 'infra:数据库')!.state).toBe('infra')
  })

  it('部署进行中时高亮目标服务并动画化总干线，SQL 迁移待批准时闸门亮黄灯', () => {
    const rel: Release = {
      id: 'REL-9', project: 'xunyan', env: 'xunyan/prod', version: '20261225-XY-T1-c916cbf', commit: 'c916cbf',
      tasks: ['XY-1'], topics: ['XY-T1'], status: '待批准', checks: [], updatedAt: 2000,
      services: ['api'], migrations: ['worker/sql/1048_idx.sql'], approver: 'user',
    }
    const g = buildDeployFactoryGraph(env, [rel], [])
    expect(g.nodes.find((n) => n.id === 'st:gate')!.state).toBe('warn')
    expect(g.nodes.find((n) => n.id === 'st:gate')!.tag).toBe('DB & HUMAN GATE')

    const liveDeploying: Release = { ...rel, status: '部署中', migrations: [] }
    const g2 = buildDeployFactoryGraph(env, [liveDeploying], [])
    expect(g2.nodes.find((n) => n.id === 'svc:api')!.state).toBe('run')
    expect(g2.nodes.find((n) => n.id === 'svc:api')!.targeted).toBe(true)
    expect(g2.edges.find((e) => e.id === 'rollout->fleet')!.animated).toBe(true)
  })

  it('已回退或失败时点亮红色虚线回滚轨，且支持原型无 services 列表降级', () => {
    const protoEnv: Environment = { ...env, services: undefined, health: '正常' }
    const rbRel: Release = {
      id: 'REL-8', project: 'xunyan', env: 'xunyan/prod', version: 'v1.4.2', commit: '7c20be1',
      tasks: ['RP-06'], status: '已回退', checks: [], rollbackTo: { version: 'v1.4.1', commit: '91d00fe' }, updatedAt: 3000,
    }
    const g = buildDeployFactoryGraph(protoEnv, [rbRel], [])
    expect(g.summary.managed).toBe(1)
    expect(g.nodes.find((n) => n.id === 'st:rollback')!.state).toBe('warn')
    expect(g.edges.find((e) => e.id === 'smoke->rollback')!.danger).toBe(true)
    expect(g.edges.find((e) => e.id === 'smoke->rollback')!.active).toBe(true)
  })

  it('准备失败只标红准备工位：现网未改动，不画探活失败，不点亮回滚轨', () => {
    const rel: Release = {
      id: 'REL-10', project: 'xunyan', env: 'xunyan/prod', version: '20261225-XY-T1-bad', commit: 'bad0000',
      tasks: ['XY-1'], status: '准备失败', checks: [], updatedAt: 4000, services: ['api'],
      rollbackTo: { version: 'v1.4.1', commit: '91d00fe' },
    }
    const g = buildDeployFactoryGraph(env, [rel], [])
    const node = (id: string) => g.nodes.find((n) => n.id === id)!
    expect(node('st:build')).toMatchObject({ state: 'bad', badge: '准备失败' })
    expect(node('st:gate').state).toBe('wait')
    expect(node('st:rollout')).toMatchObject({ state: 'wait', badge: '现网未改动' })
    expect(node('st:smoke')).toMatchObject({ state: 'wait', title: '现网未改动', badge: '现网未改动' })
    expect(node('st:rollback')).toMatchObject({ state: 'wait', badge: '自愈待命' })
    expect(node('svc:api').state).toBe('ok')
    expect(g.edges.find((e) => e.id === 'smoke->rollback')!.active).toBe(false)
    expect(g.edges.filter((e) => e.source === 'st:gate' || e.source === 'st:rollout' || e.target === 'st:smoke').some((e) => e.active)).toBe(false)
  })

  it('部署失败仍画成探活失败并点亮回滚轨', () => {
    const rel: Release = {
      id: 'REL-11', project: 'xunyan', env: 'xunyan/prod', version: 'v2', commit: 'bad0000',
      tasks: [], status: '部署失败', checks: [], updatedAt: 5000, services: ['api'],
    }
    const g = buildDeployFactoryGraph(env, [rel], [])
    expect(g.nodes.find((n) => n.id === 'st:smoke')!.state).toBe('bad')
    expect(g.edges.find((e) => e.id === 'smoke->rollback')!.active).toBe(true)
  })

  it('环境要求用户批准时，闸门工位不写自动放行', () => {
    const rel: Release = {
      id: 'REL-12', project: 'xunyan', env: 'xunyan/prod', version: 'v3', commit: 'c916cbf',
      tasks: [], status: '已上线', checks: [], updatedAt: 6000, auto: true,
    }
    const gate = (approve: 'user' | 'agent') => buildDeployFactoryGraph({ ...env, approve }, [rel], []).nodes.find((n) => n.id === 'st:gate')!
    expect(gate('user').sub).toBe('环境要求用户批准')
    expect(gate('agent').sub).toBe('纯代码自动放行（CD）')
  })
})
