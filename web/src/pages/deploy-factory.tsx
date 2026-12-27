import { Background, BackgroundVariant, Controls, Handle, MarkerType, Position, ReactFlow, type Edge, type Node, type NodeProps } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import { useEffect, useMemo, useState } from 'react'
import { buildDeployFactoryGraph, type FactoryNodeSpec } from '../deploy-graph'
import type { Environment, Release } from '../model'
import type { Run } from '../pipeline'

type FactoryFlowNode = Node<{ spec: FactoryNodeSpec; selected: boolean; onPick: (s: FactoryNodeSpec) => void }, 'factory' | 'zone'>

function FactoryNode({ data }: NodeProps<FactoryFlowNode>) {
  const { spec, selected, onPick } = data
  // 只有顶部单轨工位接线；机房与基建卡片不带锚点
  const onRail = spec.kind !== 'service' && spec.kind !== 'infra'
  return (
    <div className={`df-node st-${spec.state} kind-${spec.kind}${spec.targeted ? ' is-target' : ''}${selected ? ' sel' : ''}`} style={{ width: spec.w }}>
      {onRail && spec.kind !== 'source' && <Handle type="target" position={Position.Left} className="rf-hdl" />}
      <button type="button" className="rf-stage-btn" onClick={() => onPick(spec)} aria-label={`节点 ${spec.title}`}>
        <div className="rf-stage-top">
          <span className="mono">{spec.tag}</span>
          <span className={`rf-dot st-${spec.state === 'infra' ? 'wait' : spec.state}`} aria-hidden="true" />
        </div>
        <div className="rf-stage-title">{spec.title}</div>
        <div className="rf-stage-sub">{spec.sub}</div>
        {spec.badge && <div className={`df-badge st-${spec.state}`}>{spec.badge}</div>}
      </button>
      {/* 右侧锚点须排在底部之前：未指定 sourceHandle 的边取第一个 */}
      {onRail && spec.kind !== 'rollback' && <Handle type="source" position={Position.Right} className="rf-hdl" />}
      {spec.kind === 'rollout' && <Handle type="source" id="out-bottom" position={Position.Bottom} className="rf-hdl" />}
    </div>
  )
}

/** 分组背景框：不可选中、不可聚焦、不拦截指针 */
function ZoneNode({ data: { spec } }: NodeProps<FactoryFlowNode>) {
  return (
    <div className={`df-zone zone-${spec.state === 'infra' ? 'infra' : 'fleet'}`} style={{ width: spec.w, height: spec.h }}>
      {spec.id === 'zone:fleet' && <Handle type="target" id="in-top" position={Position.Top} className="rf-hdl" />}
      <div className="df-zone-head">
        <strong>{spec.title}</strong>
        <span className="muted">{spec.sub}</span>
      </div>
    </div>
  )
}

const nodeTypes = { factory: FactoryNode, zone: ZoneNode }
/** 底部多留一条给缩放控件；只在挂载（含切换环境）和用户点复位时适配视口 */
const FIT = { padding: { top: '12px', x: '12px', bottom: '44px' } } as const

/** Railway 式 2D 自动化部署产线画布：宽屏 @xyflow/react 动态拓扑（浅/深双主题自适应），窄屏自动降级为紧凑状态格 */
export function DeployFactoryCanvas({
  env, releases, runs, selectedNodeId, onSelect,
}: {
  env: Environment
  releases: Release[]
  runs: Run[]
  selectedNodeId?: string
  onSelect: (spec: FactoryNodeSpec) => void
}) {
  const [desktop, setDesktop] = useState(() => matchMedia('(min-width: 768px)').matches)
  useEffect(() => {
    const mq = matchMedia('(min-width: 768px)')
    const on = () => setDesktop(mq.matches)
    mq.addEventListener('change', on)
    return () => mq.removeEventListener('change', on)
  }, [])

  const graph = useMemo(() => buildDeployFactoryGraph(env, releases, runs), [env, releases, runs])

  const rfNodes = useMemo<FactoryFlowNode[]>(() => graph.nodes.map((spec) => ({
    id: spec.id,
    position: { x: spec.x, y: spec.y },
    data: { spec, selected: selectedNodeId === spec.id, onPick: onSelect },
    draggable: false,
    ...(spec.kind === 'zone'
      ? { type: 'zone' as const, selectable: false, focusable: false, zIndex: -1, style: { pointerEvents: 'none' as const } }
      : { type: 'factory' as const, selectable: true }),
  })), [graph.nodes, selectedNodeId, onSelect])

  const rfEdges = useMemo<Edge[]>(() => graph.edges.map((e) => {
    const stroke = e.danger ? 'var(--bad)' : e.active ? 'var(--accent)' : 'var(--muted)'
    return {
      id: e.id,
      source: e.source,
      target: e.target,
      sourceHandle: e.sourceHandle,
      targetHandle: e.targetHandle,
      type: 'smoothstep',
      // 工位间距与总干线落差都不到默认 offset(20) 的两倍，不收小会折返出锯齿
      pathOptions: { borderRadius: 10, offset: 8 },
      animated: Boolean(e.animated),
      style: { stroke, strokeWidth: e.active ? 2 : 1.4, strokeDasharray: e.dashed ? '5 4' : undefined },
      markerEnd: { type: MarkerType.ArrowClosed, color: stroke, width: 14, height: 14 },
    }
  }), [graph.edges])

  if (!desktop) {
    const stations = graph.nodes.filter((n) => n.kind !== 'service' && n.kind !== 'infra' && n.kind !== 'zone')
    const fleet = graph.nodes.filter((n) => n.kind === 'service' || n.kind === 'infra')
    return (
      <div className="wb-stage-mobile" aria-label={`${env.name} 部署产线`}>
        <div className="wb-stage-group">
          <div className="wb-subhead">部署流水线工位</div>
          <ul className="wb-task-rows">
            {stations.map((spec) => (
              <li key={spec.id} className={selectedNodeId === spec.id ? 'on' : ''}>
                <button type="button" className="wb-task-btn" aria-label={`节点 ${spec.title}`} onClick={() => onSelect(spec)}>
                  <span className={`rf-dot st-${spec.state === 'infra' ? 'wait' : spec.state}`} aria-hidden="true" />
                  <span className="wb-task-title">{spec.title}</span>
                  <span className="muted" style={{ fontSize: 11 }}>{spec.badge ?? spec.sub}</span>
                </button>
              </li>
            ))}
          </ul>
        </div>
        <div className="wb-stage-group">
          <div className="wb-subhead">线上应用与基建（{fleet.length}）</div>
          <ul className="wb-task-rows">
            {fleet.map((spec) => (
              <li key={spec.id} className={selectedNodeId === spec.id ? 'on' : ''}>
                <button type="button" className="wb-task-btn" aria-label={`节点 ${spec.title}`} onClick={() => onSelect(spec)}>
                  <span className={`rf-dot st-${spec.state === 'infra' ? 'wait' : spec.state}`} aria-hidden="true" />
                  <span className="wb-task-title">{spec.title}</span>
                  <span className="mono muted" style={{ fontSize: 11 }}>{spec.badge ?? spec.sub}</span>
                </button>
              </li>
            ))}
          </ul>
        </div>
      </div>
    )
  }

  return (
    <div className="rf-wrap" aria-label={`${env.name} 部署产线画布`}>
      <div className="between" style={{ fontSize: 12 }}>
        <div className="meta">
          <span>托管应用 <strong>{graph.summary.managed}</strong></span>
          <span>正常 <strong>{graph.summary.healthy}</strong></span>
          {graph.summary.updating > 0 && <span>更新中 <strong>{graph.summary.updating}</strong></span>}
          {graph.summary.behind > 0 && <span>待更新/漂移 <strong>{graph.summary.behind}</strong></span>}
          {graph.summary.abnormal > 0 && <span style={{ color: 'var(--bad)' }}>异常 <strong>{graph.summary.abnormal}</strong></span>}
          {graph.summary.infra > 0 && <span>第三方基建 <strong>{graph.summary.infra}</strong></span>}
        </div>
        <span className="muted">点击任意工位或应用卡片，右侧实时联动版本与日志</span>
      </div>
      <div className="rf-canvas" style={{ height: graph.height }}>
        <ReactFlow
          // 服务清单首次采集到之前画的是占位节点，采集到后按首次挂载处理
          key={`${env.id}:${env.services?.length ? 'services' : 'placeholder'}`}
          nodes={rfNodes}
          edges={rfEdges}
          nodeTypes={nodeTypes}
          fitView
          fitViewOptions={FIT}
          minZoom={0.35}
          maxZoom={1.35}
          nodesDraggable={false}
          nodesConnectable={false}
          panOnDrag
          zoomOnScroll={false}
          proOptions={{ hideAttribution: true }}
        >
          <Background variant={BackgroundVariant.Dots} gap={18} size={1} color="var(--line)" />
          <Controls position="bottom-right" orientation="horizontal" showInteractive={false} fitViewOptions={FIT} />
        </ReactFlow>
      </div>
      <div className="rf-legend">
        <span><i className="rf-dot st-ok" />运行正常/已通过</span>
        <span><i className="rf-dot st-run" />构建或滚动更新中</span>
        <span><i className="rf-dot st-warn" />落后/漂移/待处理</span>
        <span><i className="rf-dot st-bad" />异常/回滚</span>
        <span><i className="rf-dot st-wait" />第三方只读/待机</span>
        <span><i className="df-legend-target" />本次发布目标</span>
      </div>
    </div>
  )
}
