import { describe, expect, it } from 'vitest'
import { tasks } from '../src/data'
import { missingForClose, type Task } from '../src/model'
import { RECEIPT_LIMIT, missingForVerify, receipt, receiptBytes, type Run } from '../src/pipeline'
import { runs } from '../src/runs'
import { createStore } from '../src/store'

const pick = (id: string): Task => structuredClone(tasks.find((t) => t.id === id)!)
const failed = (): Run => structuredClone(runs.find((r) => r.id === 'RUN-52')!)

describe('回执', () => {
  it('500 条超长失败仍不超过 1 KB，且是完整的 JSON', () => {
    const run = failed()
    run.failures = Array.from({ length: 500 }, (_, i) => ({ name: `用例${i}`.repeat(80), message: '错误信息'.repeat(4000) }))
    expect(receiptBytes(run)).toBeLessThanOrEqual(RECEIPT_LIMIT)
    const r = JSON.parse(receipt(run))
    expect(r).toMatchObject({ run: 'RUN-52', status: '失败' })
    expect((r.failures?.length ?? 0) + r.more_failures).toBe(500)
  })
  it('不含内嵌图片和日志正文', () => {
    const run = failed()
    run.failures = [{ name: '截图不一致', message: `差异 data:image/png;base64,${'A'.repeat(5000)}` }]
    expect(receipt(run)).not.toMatch(/data:|base64|AAAA/)
    expect(receipt(run)).not.toContain('启动浏览器')
  })
  it('示例运行都在上限内', () => runs.forEach((r) => expect(receiptBytes(r)).toBeLessThanOrEqual(RECEIPT_LIMIT)))
})

describe('验证流水线', () => {
  it('没有提交、没有查验、查验后改动都会拦截', () => {
    const t = pick('UI-06')
    expect(missingForVerify(t)).toEqual([])
    t.testReview!.currentHash = '改过'
    expect(missingForVerify(t).join()).toContain('重新查验')
    delete t.testReview
    delete t.delivery
    expect(missingForVerify(t)).toHaveLength(2)
  })
  it('关闭任务要求当前提交已通过流水线', () => {
    const t = pick('RP-11')
    expect(missingForClose(t)).toEqual([])
    t.verified!.commit = '旧提交'
    expect(missingForClose(t).join()).toContain('不是当前提交')
    delete t.verified
    expect(missingForClose(t).join()).toContain('没有通过的验证流水线')
  })
  it('运行完成后写入结果，同一提交再次触发时复用', () => {
    const s = createStore()
    const first = s.verify('UI-06')
    expect(first.reused).toBeUndefined()
    expect(s.verify('UI-06')).toMatchObject({ run: first.run, reused: true })
    for (let i = 1; i <= 6; i++) s.tick(i)
    const state = s.get()
    expect(state.runs.find((r) => r.id === first.run)?.status).toBe('通过')
    expect(state.tasks.find((t) => t.id === 'UI-06')?.verified).toEqual({ run: first.run, commit: 'b77f015' })
    expect(s.verify('UI-06').reused).toBe(true)
  })
  it('批准部署推进同一条发布流水线，回退后状态同步', () => {
    const s = createStore()
    const run = () => s.get().runs.find((r) => r.release === 'REL-8')!
    expect(run().status).toBe('等待批准')
    s.deploy('REL-8')
    expect(run().status).toBe('运行中')
    for (let i = 1; i <= 12; i++) s.tick(i)
    expect(run().status).toBe('通过')
    s.rollback('REL-8', '测试')
    expect(run().status).toBe('已回退')
  })
})
