import { afterEach, expect, test, vi } from 'vitest'
import { GROUPS, INSTALL_CMD, Unsupported, chosenClients, getJson, safeUrl, vtag, type ClientInfo } from '../src/pages/setup'

const client = (id: string, patch: Partial<ClientInfo> = {}): ClientInfo => ({
  id, name: id, tier: 1, category: 'agent', installed: true, supportsProvision: true, provisioned: false, summary: id, ...patch,
})

afterEach(() => vi.unstubAllGlobals())

test('只提交亲手勾选、支持写入且尚未接入的客户端', () => {
  const list = [client('a'), client('b', { provisioned: true }), client('c', { supportsProvision: false }), client('d')]
  expect(chosenClients(list, [])).toEqual([])
  expect(chosenClients(list, ['a', 'b', 'c', 'gone']).map((c) => c.id)).toEqual(['a'])
})

test('每个客户端只落在一个分组，工具和运行时不会丢', () => {
  const list = [client('t1'), client('orca', { category: 'runtime' }), client('t2', { tier: 2 }), client('t3', { tier: 3 }), client('git', { tier: 0, category: 'tool' })]
  expect(GROUPS.map((g) => list.filter(g.has).map((c) => c.id))).toEqual([['t1', 'orca'], ['t2'], ['t3'], ['git']])
})

test('版本号、外链与升级命令口径', () => {
  expect([vtag('1.0.0'), vtag('v1.1.0')]).toEqual(['v1.0.0', 'v1.1.0'])
  expect(safeUrl('https://example.com/x', 'https://fallback')).toBe('https://example.com/x')
  for (const bad of [undefined, '', 'javascript:alert(1)', 'file:///etc/passwd']) expect(safeUrl(bad, 'https://fallback')).toBe('https://fallback')
  expect(INSTALL_CMD).toBe('curl -fsSL https://chentaoyu.github.io/gatehelm/install.sh | bash')
})

test('旧后台与异常返回不会被当成真实数据', async () => {
  const answer = (body: string, status = 200) => vi.stubGlobal('fetch', async () => new Response(body, { status }))
  const read = () => getJson<{ version: string }>('/api/meta', (b) => typeof b.version === 'string')
  for (const [body, status] of [['Not Found', 404], ['{}', 200], ['<!doctype html>', 200], ['null', 200]] as const) {
    answer(body, status)
    await expect(read()).rejects.toBeInstanceOf(Unsupported)
  }
  answer('boom', 500)
  await expect(read()).rejects.toThrow('HTTP 500')
  await expect(read()).rejects.not.toBeInstanceOf(Unsupported)
  answer('{"version":"1.0.0"}')
  await expect(read()).resolves.toEqual({ version: '1.0.0' })
})
