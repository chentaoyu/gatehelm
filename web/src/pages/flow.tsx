import { HolderOutlined } from '@ant-design/icons'
import { DragDropContext, Draggable, Droppable, type DropResult } from '@hello-pangea/dnd'
import { Link } from '@tanstack/react-router'
import { App, Segmented, Select } from 'antd'
import { useState } from 'react'
import { COLUMNS, RISK, STATUS, dropTargets, type Risk, type Status, type Task } from '../model'
import { ReturnModal, TaskCard, useAct } from '../parts'
import { store, useScoped } from '../store'
import { TaskInspectorDrawer } from '../workbench'
import { Milestones } from './milestones'

function Board({ tasks }: { tasks: Task[] }) {
  const { connected } = useScoped()
  const { modal, message } = App.useApp()
  const act = useAct()
  const [from, setFrom] = useState<Status>()
  const [returning, setReturning] = useState<string>()
  const [peeking, setPeeking] = useState<string>()
  const of = (s: Status) => tasks.filter((t) => t.status === s)
  const refuse = (title: string, missing: string[]) =>
    modal.warning({ title, content: <ul className="missing">{missing.map((m) => <li key={m}>{m}</li>)}</ul>, okText: '知道了' })

  const drop = ({ source, destination, draggableId: id }: DropResult) => {
    setFrom(undefined)
    if (!destination) return
    const [a, b] = [source.droppableId as Status, destination.droppableId as Status]
    if (!dropTargets(a).includes(b)) return
    void act(async () => {
      if (a === b) {
        if (source.index === destination.index) return
        const order = of(a).map((t) => t.id)
        order.splice(destination.index, 0, ...order.splice(source.index, 1))
        await store.prioritize(id, order)
      } else if (b === 'running') {
        const missing = await store.dispatch(id)
        if (missing.length) refuse('还不能派工', missing)
        else message.success('已派工')
      } else if (b === 'done') {
        const missing = await store.close(id)
        if (missing.length) refuse(`还缺 ${missing.length} 项，不能关闭`, missing)
        else message.success('任务已关闭')
      } else setReturning(id)
    })
  }

  return (
    <DragDropContext onDragStart={(s) => setFrom(s.source.droppableId as Status)} onDragEnd={drop}
      dragHandleUsageInstructions="按空格拿起任务，用方向键移动，再按空格放下，按 Esc 取消。">
      <div className="board" tabIndex={0} role="region" aria-label="任务看板，可横向滚动">
        {COLUMNS.map((s) => {
          const allowed = from ? dropTargets(from).includes(s) : false
          return (
            <section key={s} className={`col${from ? (allowed ? ' can-drop' : ' no-drop') : ''}`} aria-label={STATUS[s].label}>
              <div className="col-head"><span>{STATUS[s].label}</span><span className="muted">{of(s).length}</span></div>
              <Droppable droppableId={s} isDropDisabled={!allowed}>
                {(p) => (
                  <div ref={p.innerRef} {...p.droppableProps} className="col-body">
                    {of(s).map((t, i) => (
                      <Draggable key={t.id} draggableId={t.id} index={i} isDragDisabled={!connected || !dropTargets(s).length}>
                        {(d, snap) => (
                          <div ref={d.innerRef} {...d.draggableProps} className={snap.isDragging ? 'dragging' : undefined}>
                            <TaskCard task={t} onPeek={setPeeking} handle={dropTargets(s).length > 0 && (
                              <span {...d.dragHandleProps} className="handle" aria-label={`移动 ${t.id}`}><HolderOutlined /></span>
                            )} />
                          </div>
                        )}
                      </Draggable>
                    ))}
                    {p.placeholder}
                    {!of(s).length && !from && <div className="empty">暂无任务</div>}
                  </div>
                )}
              </Droppable>
            </section>
          )
        })}
      </div>
      <ReturnModal id={returning} onClose={() => setReturning(undefined)} />
      <TaskInspectorDrawer taskId={peeking} onClose={() => setPeeking(undefined)} />
    </DragDropContext>
  )
}

export function Flow() {
  const { tasks, milestones } = useScoped()
  const [mode, setMode] = useState<'看板' | '里程碑'>('看板')
  const [risk, setRisk] = useState<Risk | 'all'>('all')
  const [milestone, setMilestone] = useState('all')
  const picked = milestones.some((m) => m.id === milestone) ? milestone : 'all'
  const shown = tasks.filter((t) => (risk === 'all' || t.risk === risk) && (picked === 'all' || t.milestone === picked))
  return (
    <div className="stack">
      <div className="between">
        <Segmented options={['看板', '里程碑']} value={mode} onChange={setMode} />
        {mode === '看板' && <span className="between">
          <span className="muted hint">带 <HolderOutlined /> 的任务可以拖动，其余由平台推进</span>
          <Select aria-label="按里程碑筛选" value={picked} onChange={setMilestone} style={{ width: 180 }}
            options={[{ value: 'all', label: '全部主题 / 里程碑' }, ...milestones.map((m) => ({ value: m.id, label: `${m.id} ${m.name}` }))]} />
          <Select aria-label="按风险筛选" value={risk} onChange={setRisk} style={{ width: 110 }}
            options={[{ value: 'all', label: '全部风险' }, ...Object.entries(RISK).map(([value, r]) => ({ value: value as Risk, label: r.label }))]} />
        </span>}
      </div>
      {mode === '看板' ? <Board tasks={shown} /> : <Milestones />}
      {mode === '看板' && <Link to="/review" className="muted">已归档的任务在“复盘与归档”</Link>}
    </div>
  )
}
