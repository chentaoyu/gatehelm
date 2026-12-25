import { Background, BackgroundVariant, Controls, Handle, MarkerType, Position, ReactFlow, type Edge, type Node, type NodeProps } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { useEffect, useMemo, useState } from 'react'
import { buildTopicPipelineGraph, type PipelineNodeSpec } from '../pipeline-graph'
import type { DeliveryMode, Environment, Milestone, Release, Task } from '../model'

const STAGE_HEADERS = [
  { num: 1, title: '1. 需求与设计', en: 'Spec' },
  { num: 2, title: '2. 并行任务 & QA', en: 'Tasks' },
  { num: 3, title: '3. 集成合入', en: 'Merge' },
  { num: 4, title: '4. 构建与闸门', en: 'Gate' },
  { num: 5, title: '5. 生产与自愈', en: 'Prod' },
] as const

const STATE_WORD: Record<PipelineNodeSpec['state'], string> = {
  ok: '已通过', run: '进行中', warn: '待确认', bad: '异常', wait: '等待前置', undo: '自愈支路',
}

type StageFlowNode = Node<{ spec: PipelineNodeSpec; selected: boolean; onPick: (s: PipelineNodeSpec) => void }, 'stage'>

function StageNode({ data }: NodeProps<StageFlowNode>) {
  const { spec, selected, onPick } = data
  const verticalTop = spec.kind === 'gate' || spec.kind === 'undo'
  const verticalBottom = spec.kind === 'build' || spec.kind === 'prod'
  return (
    <div className={`rf-stage-node st-${spec.state}${selected ? ' sel' : ''}`}>
      <Handle type="target" position={verticalTop ? Position.Top : Position.Left} className="rf-hdl" />
      <button type="button" className="rf-stage-btn" onClick={() => onPick(spec)} aria-label={`${spec.tag} ${spec.title}`}>
        <div className="rf-stage-top">
          <span className="mono">{spec.tag}</span>
          <span className={`rf-dot st-${spec.state}`} aria-hidden="true" />
        </div>
        <div className="rf-stage-title">{spec.title}</div>
        <div className="rf-stage-sub">{spec.sub}</div>
      </button>
      <Handle type="source" position={verticalBottom ? Position.Bottom : Position.Right} className="rf-hdl" />
    </div>
  )
}

const nodeTypes = { stage: StageNode }
/** 只在挂载（含切换主题）和用户点复位时适配视口，之后保留手动平移与缩放 */
const FIT = { padding: 0.12 }
/** 三阶段内容少，限制放大倍数 */
const FIT_SHORT = { padding: 0.12, maxZoom: 1.1 }

/** Topic 交付画布（五阶段，纯代码合并交付为三阶段）：宽屏渲染 @xyflow/react 交互式 DAG，窄屏（< 768px）自动降级为纵向阶段卡确保 390px 零溢出 */
export function TopicPipelineCanvas({
  topic, tasks, releases, environments, deliveryMode, selectedNodeId, onSelect,
}: {
  topic: Milestone
  tasks: Task[]
  releases: Release[]
  environments: Environment[]
  deliveryMode?: DeliveryMode
  selectedNodeId?: string
  onSelect: (spec: PipelineNodeSpec) => void
}) {
  const [desktop, setDesktop] = useState(() => matchMedia('(min-width: 768px)').matches)
  useEffect(() => {
    const mq = matchMedia('(min-width: 768px)')
    const on = () => setDesktop(mq.matches)
    mq.addEventListener('change', on)
    return () => mq.removeEventListener('change', on)
  }, [])

  const graph = useMemo(
    () => buildTopicPipelineGraph(topic, tasks, releases, environments, deliveryMode),
    [topic, tasks, releases, environments, deliveryMode],
  )
  const short = graph.stageCount === 3
  const headers = short ? [STAGE_HEADERS[0], STAGE_HEADERS[1], { num: 3, title: '3. 集成合入交付', en: 'Merge' }] : STAGE_HEADERS
  const fit = short ? FIT_SHORT : FIT

  const rfNodes = useMemo<StageFlowNode[]>(() => graph.nodes.map((spec) => ({
    id: spec.id,
    type: 'stage',
    position: { x: spec.x, y: spec.y },
    data: { spec, selected: selectedNodeId === spec.id, onPick: onSelect },
    draggable: false,
    selectable: true,
  })), [graph.nodes, selectedNodeId, onSelect])

  const rfEdges = useMemo<Edge[]>(() => graph.edges.map((e) => {
    const stroke = e.danger ? 'var(--bad)' : e.active ? 'var(--accent)' : 'var(--muted)'
    return {
      id: e.id,
      source: e.source,
      target: e.target,
      animated: e.active && !e.dashed && (graph.nodes.find((n) => n.id === e.target)?.state === 'run'),
      style: { stroke, strokeWidth: e.active ? 2 : 1.5, strokeDasharray: e.dashed ? '5 4' : undefined },
      markerEnd: { type: MarkerType.ArrowClosed, color: stroke, width: 14, height: 14 },
    }
  }), [graph.edges, graph.nodes])

  if (!desktop) {
    return (
      <div className="wb-stage-mobile" aria-label={`${topic.id} ${short ? '三' : '五'}阶段交付流`}>
        {headers.map((st) => {
          const items = graph.nodes.filter((n) => n.stage === st.num)
          if (!items.length) return null
          return (
            <div key={st.num} className="wb-stage-group">
              <div className="wb-subhead">{st.title}</div>
              <ul className="wb-task-rows">
                {items.map((spec) => (
                  <li key={spec.id} className={selectedNodeId === spec.id ? 'on' : ''}>
                    <button type="button" className="wb-task-btn" onClick={() => onSelect(spec)}>
                      <span className={`rf-dot st-${spec.state}`} aria-hidden="true" />
                      <span className="mono">{spec.tag}</span>
                      <span className="wb-task-title">{spec.title}</span>
                      <span className="muted" style={{ fontSize: 11 }}>{STATE_WORD[spec.state]}</span>
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )
        })}
      </div>
    )
  }

  return (
    <div className="rf-wrap" aria-label={`${topic.id} 交付流水线画布`}>
      <div className={`rf-stage-bar${short ? ' three' : ''}`}>
        {headers.map((st) => (
          <span key={st.num} className="rf-stage-hdr"><strong>{st.title}</strong><span className="muted">{st.en}</span></span>
        ))}
      </div>
      <div className="rf-canvas" style={{ height: graph.height }}>
        <ReactFlow
          key={`${topic.id}-${graph.stageCount}`}
          nodes={rfNodes}
          edges={rfEdges}
          nodeTypes={nodeTypes}
          fitView
          fitViewOptions={fit}
          minZoom={0.32}
          maxZoom={1.35}
          nodesDraggable={false}
          nodesConnectable={false}
          panOnDrag
          zoomOnScroll={false}
          proOptions={{ hideAttribution: true }}
        >
          <Background variant={BackgroundVariant.Dots} gap={18} size={1} color="var(--line)" />
          <Controls showInteractive={false} fitViewOptions={fit} />
        </ReactFlow>
      </div>
      <div className="rf-legend">
        <span><i className="rf-dot st-ok" />已通过</span>
        <span><i className="rf-dot st-run" />执行中</span>
        <span><i className="rf-dot st-warn" />待审批/待合入</span>
        <span><i className="rf-dot st-bad" />冲突/失败</span>
        <span><i className="rf-dot st-wait" />等待前置</span>
        <span className="muted">· 当前策略：{graph.riskPolicy} · 点击任意节点联动右侧检视</span>
      </div>
    </div>
  )
}
