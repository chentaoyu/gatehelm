import { useSyncExternalStore } from 'react'
import * as seed from './data'
import { createLive } from './live'
import type { Run } from './pipeline'
import { runs } from './runs'
import type { Checkpoint, Decision, DoctorCheck, Environment, Lease, LogEvent, Milestone, ModelCatalogState, PoolPolicy, Project, Quota, Release, Scorecard, Task } from './model'

export interface State {
  projects: Project[]; tasks: Task[]; events: LogEvent[]; decisions?: Decision[]; milestones: Milestone[]
  environments: Environment[]; releases: Release[]; runs: Run[]; quota: Quota
  poolPolicies?: PoolPolicy[]; leases?: Lease[]; checkpoints?: Checkpoint[]; doctorChecks?: DoctorCheck[]; scorecard?: Scorecard; models?: ModelCatalogState
}
export interface View extends State { connected: boolean; syncedAt: number; project: string }

export function createStore() {
  const { projects, tasks, events, decisions, milestones, environments, releases, quota } = seed
  let view: View = { projects, tasks, events, decisions, milestones, environments, releases, quota, runs, connected: true, syncedAt: Date.now(), project: 'all' }
  const listeners = new Set<() => void>()
  const set = (change: Partial<View>) => {
    view = { ...view, ...change }
    listeners.forEach((f) => f())
  }
  return {
    get: () => view,
    subscribe: (f: () => void) => { listeners.add(f); return () => { listeners.delete(f) } },
    selectProject: (project: string) => set({ project }),
    refresh: () => set({ syncedAt: Date.now() }),
  }
}

export type Sample = Omit<ReturnType<typeof createStore>, 'refresh'> & { refresh: () => void | Promise<void> }
export let store: Sample = createStore()
export let live = false
/** 由平台服务打开时使用真实数据；单独打开原型时没有后台，继续用示例数据 */
export async function connect() {
  const r = await fetch('/api/state').catch(() => undefined)
  if (!r?.ok || !r.headers.get('content-type')?.includes('json')) return
  store = createLive(await r.json() as State)
  live = true
}
export const useStore = () => useSyncExternalStore(store.subscribe, store.get)
export function useScoped() {
  const v = useStore()
  const inScope = (p: string) => v.project === 'all' || v.project === p
  return {
    ...v,
    projects: v.projects.filter((p) => inScope(p.id)),
    tasks: v.tasks.filter((t) => inScope(t.project)),
    events: v.events.filter((e) => inScope(e.project)),
    decisions: (v.decisions ?? []).filter((d) => inScope(d.project)),
    milestones: v.milestones.filter((m) => inScope(m.project)),
    environments: v.environments.filter((e) => inScope(e.project)),
    releases: v.releases.filter((r) => inScope(r.project)),
    runs: v.runs.filter((r) => inScope(r.project)),
    checkpoints: (v.checkpoints ?? []).filter((c) => inScope(c.project)),
    allProjects: v.projects,
  }
}
