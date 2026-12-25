import { describe, expect, it } from 'vitest'
import { environments, milestones, projects, releases, tasks } from '../src/data'
import { dropTargets, inbox, liveIn, milestoneState, missingForClose, missingForDispatch, missingForRelease, type Release, type Task } from '../src/model'
import { createStore } from '../src/store'

const pick = (id: string): Task => structuredClone(tasks.find((t) => t.id === id)!)

describe('关闭门禁', () => {
  it('证据齐全时放行', () => expect(missingForClose(pick('RP-11'))).toEqual([]))

  it.each<[string, (t: Task) => void, string]>([
    ['验收未通过', (t) => { t.criteria[0].state = 'pending' }, '验收未通过'],
    ['没有证据', (t) => { delete t.criteria[0].evidence }, '缺少证据'],
    ['没有验收标准', (t) => { t.criteria = [] }, '没有验收标准'],
    ['派工没有结果', (t) => { delete t.dispatches[0].outcome }, '没有登记结果'],
    ['没有用量也没有原因', (t) => { delete t.dispatches[0].tokens }, '没有用量'],
    ['没有豁免理由', (t) => { delete t.reviewExempt }, '豁免理由'],
    ['没有剩余风险', (t) => { delete t.remainingRisk }, '剩余风险'],
    ['中风险不能豁免审查', (t) => { t.risk = 'medium' }, '缺少独立审查'],
  ])('%s时拦截', (_, change, expected) => {
    const t = pick('RP-11')
    change(t)
    expect(missingForClose(t).join()).toContain(expected)
  })

  it('高风险任务不接受同家族审查', () => {
    const t = pick('RP-10')
    expect(missingForClose(t).join()).toContain('不同模型家族')
    t.dispatches[1].family = 'claude'
    expect(missingForClose(t).join()).not.toContain('不同模型家族')
  })
})

describe('状态存储', () => {
  it('缺项时任务保持待验收并留下日志', () => {
    const s = createStore()
    expect(s.close('RP-10').length).toBeGreaterThan(0)
    expect(s.get().tasks.find((t) => t.id === 'RP-10')!.status).toBe('accept')
    expect(s.get().events.at(-1)!.text).toContain('拒绝关闭')
  })
  it('断线时画面停住且不能操作，重连后按序补齐', () => {
    const s = createStore()
    const before = s.get().events.length
    s.setConnected(false)
    s.tick(0); s.tick(1)
    expect(s.get().events.length).toBe(before)
    expect(() => s.close('RP-11')).toThrow('断开')
    s.setConnected(true)
    expect(s.get().events.map((e) => e.seq)).toEqual(Array.from({ length: before + 2 }, (_, i) => i + 1))
  })
  it('批准派工后任务进入执行中，暂不派工则不变', () => {
    const status = (answer: string) => {
      const s = createStore()
      s.answer('Q-4', answer)
      return s.get().tasks.find((t) => t.id === 'UI-08')!.status
    }
    expect(status('批准派工')).toBe('running')
    expect(status('暂不派工')).toBe('ready')
  })
  it('同一个问题只能回答一次', () => {
    const s = createStore()
    s.answer('Q-5', '支持退订')
    expect(() => s.answer('Q-5', '先不支持')).toThrow('已经处理')
  })
})

describe('派工门禁与里程碑', () => {
  const project = projects.find((p) => p.id === 'demo-ui')!
  it.each<[string, Parameters<typeof missingForDispatch>, string]>([
    ['依赖未完成', [pick('UI-09'), tasks, project], '依赖未完成：UI-05'],
    ['项目未确认信任', [pick('UI-08'), tasks, { ...project, trusted: false }], '确认信任'],
    ['项目已暂停', [pick('UI-08'), tasks, { ...project, paused: true }], '暂停'],
    ['依赖不存在', [{ ...pick('UI-08'), dependsOn: ['XX-1'] }, tasks, project], 'XX-1'],
  ])('%s时不能派工', (_, args, expected) => expect(missingForDispatch(...args).join()).toContain(expected))
  it('条件齐全时可以派工', () => expect(missingForDispatch(pick('UI-08'), tasks, project)).toEqual([]))
  it('暂停项目后批准派工会被拒绝，问题仍保留', () => {
    const s = createStore()
    s.togglePause('demo-ui')
    expect(() => s.answer('Q-4', '批准派工')).toThrow('暂停')
    expect(s.get().decisions.find((d) => d.id === 'Q-4')!.answer).toBeUndefined()
  })
  it('平台推进的状态不能由用户拖动', () => expect((['clarify', 'running', 'blocked', 'done'] as const).flatMap(dropTargets)).toEqual([]))

  const m = (id: string) => milestones.find((x) => x.id === id)!
  it('任务全关闭但达成条件未满足时，不算达成', () => {
    expect(milestoneState(m('R1'), tasks).health).toBe('已达成')
    expect(milestoneState({ ...m('R1'), exit: [{ text: 'x', met: false }] }, tasks).health).not.toBe('已达成')
  })
  it('没有任务的里程碑不算达成', () => expect(milestoneState(m('R1'), []).health).not.toBe('已达成'))
  it('有阻塞、逾期、未开始分别显示', () => {
    expect(milestoneState(m('U1'), tasks).health).toBe('有阻塞')
    expect(milestoneState(m('R2'), tasks, m('R2').target + 1).health).toBe('已逾期')
    expect(milestoneState(m('R3'), tasks).health).toBe('未开始')
  })
  it('待办只包含真正等用户的事', () => {
    const s = createStore().get()
    expect(inbox(s).acceptable.map((t) => t.id)).toEqual(['RP-11'])
    expect(inbox(s).untrusted).toHaveLength(1)
  })
})

describe('部署', () => {
  const rel = (change: Partial<Release> = {}): Release => ({ ...structuredClone(releases.find((r) => r.id === 'REL-8')!), ...change })
  it('条件齐全时可以部署', () => expect(missingForRelease(rel(), tasks, releases)).toEqual([]))
  it.each<[string, Release, string]>([
    ['包含未完成任务', rel({ tasks: ['RP-06', 'RP-12'] }), '任务未完成：RP-12'],
    ['没有退回版本', rel({ rollbackTo: undefined }), '没有可退回的版本'],
    ['没有检查', rel({ checks: [] }), '没有部署前检查'],
    ['检查没有证据', rel({ checks: [{ name: '构建', state: 'pass' }] }), '检查缺少证据'],
    ['没有任务', rel({ tasks: [] }), '没有包含任何任务'],
  ])('%s时拦截', (_, r, expected) => expect(missingForRelease(r, tasks, releases).join()).toContain(expected))
  it('任务完成但没有合入时拦截', () => {
    const changed = tasks.map((t) => (t.id === 'RP-06' ? { ...t, delivery: { ...t.delivery!, merged: false } } : t))
    expect(missingForRelease(rel(), changed, releases).join()).toContain('没有合入主线')
  })
  it('同一环境不能同时部署两个版本', () => expect(missingForRelease(rel(), tasks, [...releases, rel({ id: 'REL-9', status: '部署中' })]).join()).toContain('还有部署没结束'))

  it('部署经过观察后才算上线，退回后恢复旧版本', () => {
    const s = createStore()
    const prod = () => s.get().environments.find((e) => e.id === 'report-prod')!
    const task = () => s.get().tasks.find((t) => t.id === 'RP-06')!
    expect(s.deploy('REL-8')).toEqual([])
    expect(prod().version).toBe('v1.4.1')
    s.tick(90)
    expect(prod()).toMatchObject({ version: 'v1.4.2', health: '检查中' })
    s.tick(91)
    expect(prod().health).toBe('正常')
    expect(liveIn(task(), s.get().releases, environments)?.id).toBe('REL-8')
    expect(() => s.rollback('REL-7', '误操作')).toThrow('当前运行')
    expect(() => s.rollback('REL-8', ' ')).toThrow('原因')
    s.rollback('REL-8', '页面报错')
    expect(prod()).toMatchObject({ version: 'v1.4.1', commit: '91d00fe' })
    expect(liveIn(task(), s.get().releases, environments)).toBeUndefined()
  })
  it('缺项时不会改变线上版本', () => {
    const s = createStore()
    expect(s.deploy('REL-5').length).toBeGreaterThan(0)
    s.tick(90)
    expect(s.get().environments.find((e) => e.id === 'ui-prod')!.version).toBe('v1.9.0')
  })
})
