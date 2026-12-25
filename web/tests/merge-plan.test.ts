import { describe, expect, it } from 'vitest'
import { mergePlan } from '../src/pipeline-inspector'
import { env, task, topic } from './live-mock'

const t = topic('DA-T1', 1)
const low = [task('DA-1', 'DA-T1')]

describe('合入按钮的审批与发布说明', () => {
  it('要求用户批准或含高风险任务时说明会停在待批准', () => {
    for (const plan of [
      mergePlan(t, low, [env({ approve: 'user' })]),
      mergePlan(t, [task('DA-1', 'DA-T1', { risk: 'high' })], [env({ approve: 'agent' })]),
    ]) expect(plan.label).toBe('合入主线（发布将停在待批准）')
  })

  it('高风险任务在非生产环境同样停靠；非生产的默认 approve=user 不算', () => {
    const staging = [env({ production: false, approve: 'user' })]
    expect(mergePlan(t, [task('DA-1', 'DA-T1', { risk: 'high' })], staging).label).toBe('合入主线（发布将停在待批准）')
    expect(mergePlan(t, low, staging).label).toBe('批准合入主线并部署')
  })

  it('已取消的高风险任务不计入；拿不到审批配置时不断言停靠或直通', () => {
    expect(mergePlan(t, [task('DA-1', 'DA-T1', { risk: 'high', status: 'cancelled' })], [env({ approve: 'agent' })]).label).toBe('批准合入主线并部署')
    const unknown = mergePlan(t, low, [env()])
    expect(unknown.label).toBe('合入主线并发起发布')
    expect(unknown.note).toContain('拿不到')
  })

  it('关闭自动部署或没有环境时不提供部署按钮', () => {
    expect(mergePlan({ ...t, autoDeploy: false }, low, [env()]).deploys).toBe(false)
    expect(mergePlan(t, low, []).deploys).toBe(false)
  })

  it('按主题的目标环境判断，目标不存在时不冒用生产环境的配置', () => {
    const staging = env({ id: 'demo/staging', name: '预发', production: false })
    expect(mergePlan({ ...t, targetEnv: 'staging' }, low, [env({ approve: 'user' }), staging]).note).toContain('「预发」不是生产环境')
    expect(mergePlan({ ...t, targetEnv: 'stagin' }, low, [env({ approve: 'agent' })]).note).toContain('不在当前环境列表')
  })
})
