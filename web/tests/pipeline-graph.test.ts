import { describe, expect, it } from 'vitest'
import { environments, milestones, releases, tasks } from '../src/data'
import { buildTopicPipelineGraph } from '../src/pipeline-graph'

describe('Topic 五阶段交付画布数据派生', () => {
  it('按五个阶段生成节点，并在任务之间保留 dependsOn 拓扑连线', () => {
    const r2 = milestones.find((m) => m.id === 'R2')!
    const g = buildTopicPipelineGraph(r2, tasks, releases, environments)
    expect(g.nodes.map((n) => n.stage)).toEqual(expect.arrayContaining([1, 2, 3, 4, 5]))
    expect(g.nodes.some((n) => n.id === 'task:RP-10')).toBe(true)
    expect(g.nodes.some((n) => n.id === 'merge')).toBe(true)
    expect(g.nodes.some((n) => n.id === 'gate')).toBe(true)
    expect(g.nodes.some((n) => n.id === 'prod')).toBe(true)
    expect(g.nodes.some((n) => n.id === 'undo')).toBe(true)
    // R2 含高风险任务 RP-10，闸门必须标记人工审批
    expect(g.hasHighRisk).toBe(true)
    expect(g.nodes.find((n) => n.id === 'gate')!.tag).toBe('HUMAN GATE')
  })

  it('纯低风险且集成待合入时，Stage 3 标为待确认，Stage 4 标为自动放行 CD 闸门', () => {
    const t = {
      ...milestones.find((m) => m.id === 'R1')!,
      autoDeploy: true,
      integration: {
        id: 'INT-9', topic: 'R1', project: 'demo-report', baseCommit: '1111111', commit: '2222222',
        tasks: ['RP-07', 'RP-08'], branches: ['ap/RP-07', 'ap/RP-08'], run: 'RUN-99',
        status: '待合入' as const, conflicts: [], createdAt: 1, updatedAt: 2,
      },
    }
    const g = buildTopicPipelineGraph(t, tasks, [], environments)
    expect(g.nodes.find((n) => n.id === 'merge')!.state).toBe('warn')
    expect(g.nodes.find((n) => n.id === 'gate')!.tag).toBe('CD GATE')
    expect(g.riskPolicy).toContain('自动部署')
  })

  it('合并冲突时 Stage 3 标为异常并显示冲突文件数', () => {
    const t = {
      ...milestones.find((m) => m.id === 'R1')!,
      integration: {
        id: 'INT-10', topic: 'R1', project: 'demo-report', baseCommit: '1111111', commit: null,
        tasks: ['RP-07'], branches: ['ap/RP-07'], run: null,
        status: '合并冲突' as const, conflicts: ['a.py', 'b.py'], error: 'conflict', createdAt: 1, updatedAt: 2,
      },
    }
    const g = buildTopicPipelineGraph(t, tasks, [], environments)
    const merge = g.nodes.find((n) => n.id === 'merge')!
    expect(merge.state).toBe('bad')
    expect(merge.sub).toContain('冲突 2 文件')
  })

  it('目标生产环境要求用户批准时，策略与第 4/5 阶段闸门不再声称自动部署', () => {
    const r1 = { ...milestones.find((m) => m.id === 'R1')!, autoDeploy: true }
    const withApprove = (approve: 'user' | 'agent') => environments.map((e) => (e.id === 'report-prod' ? { ...e, approve } : e))
    const released = {
      id: 'REL-20', project: 'demo-report', env: 'report-prod', version: 'v2', commit: '2222222', tasks: ['RP-07'], topics: ['R1'],
      status: '已上线' as const, checks: [], updatedAt: 10, auto: true, approver: 'agent' as const,
    }
    for (const rels of [[], [{ ...released, status: '准备中' as const }], [released]]) {
      const g = buildTopicPipelineGraph(r1, tasks, rels, withApprove('user'))
      const gate = g.nodes.find((n) => n.id === 'gate')!
      expect(g.riskPolicy).toBe('人工审批闸门（「生产」要求用户批准）')
      expect(gate.tag).toBe('HUMAN GATE')
      expect(`${g.riskPolicy}${gate.title}${gate.sub}`).not.toMatch(/自动部署|自动放行|直通/)
    }
    const agent = buildTopicPipelineGraph(r1, tasks, [released], withApprove('agent'))
    expect(agent.riskPolicy).toBe('纯代码自动部署（CD）')
    expect(agent.nodes.find((n) => n.id === 'gate')!.title).toBe('已自动放行（CD）')
  })

  it('非生产目标环境带着默认的 approve=user 也不算停靠（后台直接部署）', () => {
    const r1 = { ...milestones.find((m) => m.id === 'R1')!, autoDeploy: true, targetEnv: 'report-test' }
    const envs = environments.map((e) => ({ ...e, approve: 'user' as const }))
    const g = buildTopicPipelineGraph(r1, tasks, [], envs)
    expect(g.nodes.find((n) => n.id === 'gate')!.tag).toBe('CD GATE')
  })

  it('跳过验证的集成在待合入和已合入节点上标「未验证」，绝不显示交叉验证 ✓', () => {
    const merge = (status: '待合入' | '已合入', error: string | null) => buildTopicPipelineGraph({
      ...milestones.find((m) => m.id === 'R1')!,
      integration: {
        id: 'INT-11', topic: 'R1', project: 'demo-report', baseCommit: '1111111', commit: '2222222',
        tasks: ['RP-07'], branches: ['ap/RP-07'], run: null, status, conflicts: [], error, mergedBy: '你', createdAt: 1, updatedAt: 2,
      },
    }, tasks, [], environments).nodes.find((n) => n.id === 'merge')!
    for (const why of ['未验证（用户跳过集成验证）', '未验证（项目没有测试代码）']) {
      expect(merge('待合入', why).sub).toBe('2222222 · 未验证')
      expect(merge('已合入', why).sub).toBe('2222222 · 你 · 未验证')
    }
    expect(merge('待合入', null).sub).toBe('2222222 · 交叉验证 ✓')
    expect(merge('已合入', null).sub).toBe('2222222 · 你')
  })

  it('目标环境按配置键严格匹配；不存在时告警，不回退生产也不声称自动部署', () => {
    const envs = environments.map((e) => (e.id === 'report-prod' ? { ...e, id: 'demo-report/prod', approve: 'agent' as const } : e))
    const graph = (targetEnv: string) => buildTopicPipelineGraph({ ...milestones.find((m) => m.id === 'R1')!, autoDeploy: true, targetEnv }, tasks, [], envs)
    const node = (g: ReturnType<typeof graph>, id: string) => g.nodes.find((n) => n.id === id)!
    expect(node(graph('prod'), 'build').sub).toBe('目标：生产')
    // 拼错的键、以及显示名（后台同样拒绝）都不匹配
    for (const name of ['stagin', '生产']) {
      const g = graph(name)
      const missing = `目标环境「${name}」不存在`
      expect(g.riskPolicy).toBe(missing)
      expect(node(g, 'build')).toMatchObject({ state: 'warn', sub: missing })
      expect(node(g, 'gate')).toMatchObject({ state: 'warn', tag: 'ENV GATE', title: '目标环境缺失' })
      expect(node(g, 'prod').tag).toBe(name)
      expect(g.nodes.map((n) => `${n.title} ${n.sub}`).join()).not.toMatch(/自动部署|自动放行|生产发布|目标：生产/)
    }
  })
})
