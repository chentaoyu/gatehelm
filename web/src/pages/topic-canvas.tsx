import { Background, BackgroundVariant, Controls, Handle, MarkerType, Position, ReactFlow, useReactFlow, useViewportStore, type Edge, type Node, type NodeProps, type Viewport } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { useEffect, useMemo, useRef } from 'react'
import type { PipelineNodeSpec, TopicPipelineGraph } from '../pipeline-graph'
import type { Milestone } from '../model'

const STAGE_HEADERS = [
  { num: 1, title: '1. 需求与设计', en: 'Spec' },
  { num: 2, title: '2. 并行任务 & QA', en: 'Tasks' },
  { num: 3, title: '3. 集成合入', en: 'Merge' },
  { num: 4, title: '4. 构建与闸门', en: 'Gate' },
  { num: 5, title: '5. 生产与自愈', en: 'Prod' },
] as const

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
/** 卡片离画布边缘的像素，容得下选中边框和连接点 */
const EDGE = 12
/** 只在挂载（含切换主题）和用户点复位时适配视口，之后保留手动平移与缩放。padding 必须带单位，纯数字按像素取整，0.12 等于没有留白 */
const FIT = { padding: `${EDGE}px` } as const
/** 三阶段内容少，限制放大倍数 */
const FIT_SHORT = { ...FIT, maxZoom: 1.1 } as const

/** 打开右侧检视会让画布变窄。选中的卡片露不全时只左右平移，不改缩放；取消选中后回到原来的位置，用户自己动过视口就不还原 */
function KeepSelectedVisible({ id }: { id?: string }) {
  const { getInternalNode, getViewport, setViewport } = useReactFlow()
  const width = useViewportStore((s) => s.width)
  const moved = useRef<{ from: Viewport; to: Viewport }>(undefined)
  useEffect(() => {
    const now = getViewport()
    const last = moved.current
    const untouched = last && now.x === last.to.x && now.y === last.to.y && now.zoom === last.to.zoom
    if (!id) {
      moved.current = undefined
      if (untouched) void setViewport(last.from)
      return
    }
    const node = getInternalNode(id)
    if (!width || !node?.measured.width) return
    const left = node.internals.positionAbsolute.x * now.zoom + now.x
    const right = left + node.measured.width * now.zoom
    const dx = left < EDGE ? EDGE - left : Math.min(width - EDGE - right, 0)
    if (!dx) return
    const to = { ...now, x: now.x + dx }
    moved.current = { from: untouched ? last.from : now, to }
    void setViewport(to)
  }, [id, width, getInternalNode, getViewport, setViewport])
  return null
}

/** Topic 交付画布（五阶段，纯代码合并交付为三阶段） */
export function TopicPipelineCanvas({
  topic, graph, selectedNodeId, onSelect,
}: {
  topic: Milestone
  graph: TopicPipelineGraph
  selectedNodeId?: string
  onSelect: (spec: PipelineNodeSpec) => void
}) {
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
          <KeepSelectedVisible id={selectedNodeId} />
          <Controls showInteractive={false} fitViewOptions={fit} />
        </ReactFlow>
      </div>
      <div className="rf-legend">
        <span><i className="rf-dot st-ok" />已通过</span>
        <span><i className="rf-dot st-run" />执行中</span>
        <span><i className="rf-dot st-warn" />待处理/待合入</span>
        <span><i className="rf-dot st-bad" />冲突/失败</span>
        <span><i className="rf-dot st-wait" />等待前置</span>
        <span className="muted">· 当前策略：{graph.riskPolicy} · 点击任意节点联动右侧检视</span>
      </div>
    </div>
  )
}
