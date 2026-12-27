import type { Task, Tone } from './model'

export type StepState = 'pending' | 'running' | 'pass' | 'fail' | 'skipped' | 'waiting'
export type RunStatus = '运行中' | '等待批准' | '通过' | '失败' | '已回退' | '已取消'
export const RUN: Record<RunStatus, Tone> = { 运行中: 'accent', 等待批准: 'warn', 通过: 'ok', 失败: 'bad', 已回退: 'warn', 已取消: 'neutral' }
export interface Artifact { id: string; name: string; type: '日志' | '报告' | '图片' | '视频'; bytes: number; step?: number; url?: string; text?: string; keep: string }
export interface Run {
  id: string; project: string; kind: string; task?: string; release?: string; commit: string; trigger: string
  status: RunStatus; startedAt: number; steps: { name: string; state: StepState; seconds?: number; startedAt?: number }[]
  /** 项目内的排队位次从 1 开始，since 是入队时间（毫秒）。 */
  queue?: { position: number; since: number }
  tests?: { total: number; passed: number; failed: number; skipped: number }
  failures?: { name: string; message: string }[]
  moreFailures?: number
  /** 试跑不能用来关闭任务 */
  trial?: boolean
  artifacts: Artifact[]
}

export const queueLabel = ({ position }: NonNullable<Run['queue']>) => `排队中，第 ${position} 位`

export const VERIFY_STEPS = ['取出指定提交', '安装依赖', '类型与规范检查', '单元测试', '浏览器测试', '保存结果']
export const RELEASE_STEPS = ['构建', '部署到测试环境', '冒烟测试', '备份数据', '发布检查', '部署到生产', '健康检查']

/** 验证流水线的启动条件：代码已提交，测试代码经 QA 查验，且查验后没有再改。 */
export function missingForVerify(task: Task): string[] {
  const missing: string[] = []
  if (!task.delivery) missing.push('还没有提交代码')
  if (!task.testReview) missing.push('测试代码还没有经过 QA 查验')
  else if (task.testReview.reviewedHash !== task.testReview.currentHash) missing.push('QA 查验后测试代码又改了，需要重新查验')
  return missing
}

export const RECEIPT_LIMIT = 1024
const size = (s: string) => new TextEncoder().encode(s).length
const clip = (s: string, n: number) => {
  const flat = s.replace(/data:[^\s]*/gi, '[已省略内嵌内容]').replace(/\s+/g, ' ').trim()
  return [...flat].length > n ? `${[...flat].slice(0, n).join('')}…` : flat
}

/**
 * 返回给 Agent 的回执。只有结论、计数、最多 3 条失败摘要和链接，总长不超过 1 KB。
 * 日志、图片和视频只给数量和页面链接，不给内容。
 */
export function receipt(run: Run): string {
  const count = (t: Artifact['type']) => run.artifacts.filter((a) => a.type === t).length
  const build = (failures: number, length: number) => JSON.stringify({
    run: run.id, status: run.status, commit: run.commit,
    step: run.steps.find((s) => s.state === 'fail' || s.state === 'running' || s.state === 'waiting')?.name,
    tests: run.tests,
    failures: run.failures?.slice(0, failures).map((f) => ({ name: clip(f.name, 40), message: clip(f.message, length) })),
    more_failures: Math.max(0, (run.failures?.length ?? 0) - failures) || undefined,
    artifacts: { 日志: count('日志'), 报告: count('报告'), 图片: count('图片'), 视频: count('视频') },
    url: `http://127.0.0.1:7420/#/runs/${run.id}`,
  }, null, 1)
  for (const [n, len] of [[3, 100], [3, 40], [1, 40], [0, 0]]) {
    const text = build(n, len)
    if (size(text) <= RECEIPT_LIMIT) return text
  }
  return JSON.stringify({ run: run.id, status: run.status, url: `http://127.0.0.1:7420/#/runs/${run.id}` })
}
export const receiptBytes = (run: Run) => size(receipt(run))
export const bytes = (n: number) => (n >= 1_048_576 ? `${(n / 1_048_576).toFixed(1)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n} B`)
