/** 清单第 42 条。用例由主会话增减、另一家模型审查，见 docs/TESTING.md。 */
import { expect, test } from 'vitest'
import { tasks } from '../src/data'
import { missingForClose, type Task } from '../src/model'

const pick = (id: string): Task => structuredClone(tasks.find((t) => t.id === id)!)

test('证据不齐时如实列出缺项，齐了不再提示', () => {
  expect(missingForClose(pick('RP-11'))).toEqual([])
  const gaps: [(t: Task) => void, string][] = [
    [(t) => { t.criteria[0].state = 'pending' }, '验收未通过'],
    [(t) => { delete t.criteria[0].evidence }, '缺少证据'],
    [(t) => { t.criteria = [] }, '没有验收标准'],
    [(t) => { delete t.dispatches[0].outcome }, '没有登记结果'],
    [(t) => { delete t.dispatches[0].tokens }, '没有用量'],
    [(t) => { delete t.reviewExempt }, '豁免理由'],
    [(t) => { delete t.remainingRisk }, '剩余风险'],
    [(t) => { t.risk = 'medium' }, '缺少独立审查'],
    [(t) => { delete t.verified }, '没有通过的验证流水线'],
    [(t) => { t.verified!.commit = '0000000' }, '不是当前提交'],
    [(t) => { t.findings = [{ text: '会丢数据', blocking: true }] }, '阻断问题未处理：会丢数据'],
  ]
  for (const [change, expected] of gaps) {
    const t = pick('RP-11')
    change(t)
    expect(missingForClose(t).join()).toContain(expected)
  }
  const high = pick('RP-10')
  expect(missingForClose(high).join()).toContain('不同模型家族')
  high.dispatches[1].family = 'claude'
  expect(missingForClose(high).join()).not.toContain('不同模型家族')
})
