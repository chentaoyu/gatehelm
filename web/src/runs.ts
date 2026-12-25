import type { Artifact, Run, StepState } from './pipeline'
import { RELEASE_STEPS, VERIFY_STEPS } from './pipeline'

const ago = (min: number) => Date.now() - min * 60_000
const steps = (names: string[], states: StepState[], seconds: number[]) => names.map((name, i) => ({ name, state: states[i], seconds: seconds[i] }))
const pass = (n: number) => Array.from({ length: n }, (): StepState => 'pass')
export const log = (id: string, name: string, text: string, size: number): Artifact => ({ id, name, type: '日志', bytes: size, text, keep: '30 天' })
export const report = (id: string, size: number): Artifact => ({ id, name: '测试报告', type: '报告', bytes: size, text: '用例明细会在接入后台后由测试框架的报告文件生成。', keep: '随任务保留' })

export const runs: Run[] = [
  { id: 'RUN-52', project: 'demo-report', kind: '验证', task: 'RP-12', commit: 'a1f39c2', trigger: '主会话 A', status: '失败', startedAt: ago(6),
    steps: steps(VERIFY_STEPS, ['pass', 'pass', 'pass', 'pass', 'fail', 'pass'], [2, 14, 9, 11, 38, 1]),
    tests: { total: 46, passed: 45, failed: 1, skipped: 0 },
    failures: [{ name: '空日报不生成文件', message: '期望出现“今天没有内容”，实际开始下载空文件（export.spec.ts:41）' }],
    artifacts: [
      log('A-201', '浏览器测试日志', '20:38:02 启动浏览器\n20:38:09 通过  导出条目数一致\n20:38:21 通过  中文字体完整\n20:38:33 失败  空日报不生成文件\n          期望：今天没有内容\n          实际：开始下载 report.pdf（0 字节）\n          位置：export.spec.ts:41\n20:38:40 45 项通过，1 项失败', 418_000),
      report('A-202', 1_260_000),
      { id: 'A-203', name: '失败时的截图', type: '图片', bytes: 79264, url: '/samples/failure.png', keep: '30 天' },
      { id: 'A-204', name: '操作录像', type: '视频', bytes: 223232, url: '/samples/replay.webm', keep: '14 天' },
    ] },
  { id: 'RUN-51', project: 'demo-report', kind: '验证', task: 'RP-11', commit: '7c20be1', trigger: '主会话 A', status: '通过', startedAt: ago(28),
    steps: steps(VERIFY_STEPS, pass(6), [2, 13, 8, 10, 31, 1]), tests: { total: 44, passed: 44, failed: 0, skipped: 0 },
    artifacts: [log('A-196', '完整日志', '44 项通过，0 项失败', 392_000), report('A-197', 1_180_000)] },
  { id: 'RUN-48', project: 'demo-report', kind: '发布', release: 'REL-8', commit: '5be2c10', trigger: '合入主线', status: '等待批准', startedAt: ago(35),
    steps: steps(RELEASE_STEPS, [...pass(4), 'waiting', 'pending', 'pending'], [26, 12, 9, 4]),
    artifacts: [log('A-188', '构建与部署日志', '构建完成\n已部署到测试环境 v1.4.2\n冒烟测试 6 项通过\n备份完成并校验', 96_000)] },
  { id: 'RUN-44', project: 'demo-report', kind: '验证', task: 'RP-10', commit: 'e90d4aa', trigger: '主会话 A', status: '通过', startedAt: ago(70),
    steps: steps(VERIFY_STEPS, pass(6), [2, 13, 8, 34, 29, 1]), tests: { total: 47, passed: 47, failed: 0, skipped: 0 },
    artifacts: [log('A-171', '完整日志', '47 项通过，0 项失败', 405_000), report('A-172', 1_220_000)] },
]
