import { Link } from '@tanstack/react-router'
import { Segmented } from 'antd'
import { useState } from 'react'
import { COLUMNS, STATUS, type Status, type Task } from '../model'
import { TaskCard } from '../parts'
import { useScoped } from '../store'
import { TaskInspectorDrawer, ListFilters, useFilters } from '../workbench'
import { Milestones } from './milestones'

function Board({ tasks }: { tasks: Task[] }) {
  const { history, status } = useFilters()
  const columns: Status[] = history ? [...COLUMNS, 'cancelled', 'archived'] : COLUMNS
  const [peeking, setPeeking] = useState<string>()
  const of = (s: Status) => tasks.filter((t) => t.status === s)
  return (
    <>
      <div className="board" tabIndex={0} role="region" aria-label="任务看板，可横向滚动">
        {columns.filter((s) => !status || s === status).map((s) => {
          return (
            <section key={s} className="col" aria-label={STATUS[s].label}>
              <div className="col-head"><span>{STATUS[s].label}</span><span className="muted">{of(s).length}</span></div>
              <div className="col-body">
                {of(s).map((t) => <TaskCard key={t.id} task={t} onPeek={setPeeking} />)}
                {!of(s).length && <div className="empty">暂无任务</div>}
              </div>
            </section>
          )
        })}
      </div>
      <TaskInspectorDrawer taskId={peeking} onClose={() => setPeeking(undefined)} />
    </>
  )
}

export function Flow() {
  const { tasks, milestones } = useScoped()
  const [mode, setMode] = useState<'看板' | '里程碑'>('看板')
  const { matches, topic, risk, history, status } = useFilters()
  const archived = new Set(milestones.filter((m) => m.status === 'archived').map((m) => m.id))
  const shown = tasks.filter((t) => (history || (t.status !== 'cancelled' && t.status !== 'archived' && !archived.has(t.milestone ?? '')))
    && (!risk || t.risk === risk) && (!topic || t.milestone === topic) && (!status || t.status === status)
    && matches(t.id, t.title, t.goal, t.nonGoals))
  return (
    <div className="stack">
      <div className="between">
        <Segmented options={['看板', '里程碑']} value={mode} onChange={setMode} />
        {mode === '看板' && <ListFilters />}
      </div>
      {mode === '看板' && <div className="between muted">
        <span>共 {shown.length} 个任务</span>
      </div>}
      {mode === '看板' ? <Board tasks={shown} /> : <Milestones />}
      {mode === '看板' && <Link to="/review" className="muted">查看复盘与归档</Link>}
    </div>
  )
}
