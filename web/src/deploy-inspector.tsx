import { Link } from '@tanstack/react-router'
import { Alert, Descriptions, Tabs } from 'antd'
import { useState } from 'react'
import type { FactoryNodeSpec } from './deploy-graph'
import { SERVICE, clock, day, type Environment, type Release } from './model'
import { Mark, MigrationNotice, ReleaseTag } from './parts'
import { PodLogsPanel } from './pod-logs'
import { ReleasePreview, ReleaseLog } from './pages/services'
import { live, useStore } from './store'


/** 部署产线画布右侧固定 2D 运维控制台：选中工位或应用机柜后实时展示线上版本、实时滚动日志、发布与回退记录 */
export function DeployFactoryConsole({
  env, node, focus,
}: {
  env: Environment
  node?: FactoryNodeSpec
  /** URL 指定的发布单，未选节点时代替最新一单 */
  focus?: Release
}) {
  const { releases, milestones } = useStore()
  const [pickedRelId, setPickedRelId] = useState<string>()

  const envRels = releases
    .filter((r) => r.env === env.id && r.status !== '已取消')
    .sort((a, b) => Number(b.id.slice(4)) - Number(a.id.slice(4)))

  // === 情况 1：选中具体应用服务或第三方基建机柜 ===
  if (node && (node.kind === 'service' || node.kind === 'infra') && node.serviceName) {
    const svc = env.services?.find((s) => s.name === node.serviceName)
    const ownRels = envRels.filter((r) => svc?.whole || r.services?.includes(node.serviceName!))
    const shownRel = ownRels.find((r) => r.id === pickedRelId) ?? ownRels[0] ?? envRels[0]
    const stateText = svc?.whole
      ? ({ 正常: '正常', 异常: '异常', 检查中: '更新中', 未检查: '未知' } as const)[env.health]
      : (svc?.state ?? '未知')

    return (
      <div className="df-console-body">
        <div className="between" style={{ alignItems: 'flex-start', flexWrap: 'nowrap' }}>
          <div className="stack" style={{ gap: 4 }}>
            <div className="meta">
              <span className="mono">{node.tag}</span>
              <Mark tone={SERVICE[stateText]}>{stateText}</Mark>
              {svc?.ready && <span className="mono">{svc.ready}</span>}
            </div>
            <div className="wb-insp-title">{node.title}</div>
          </div>
          {svc?.managed && live && (
            <Link to="/service/$project/$env/$name"
              params={{ project: env.project, env: env.id.slice(env.project.length + 1), name: svc.whole ? '_' : svc.name }}
              className="muted" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>
              完整历史 →
            </Link>
          )}
        </div>

        {svc?.managed ? (
          live && <ReleasePreview env={env} services={svc.whole ? [] : [svc.name]} />
        ) : (
          <Alert type="info" showIcon title="第三方基础设施（只读观测）" description="由外部容器或托管集群运行，平台仅监测实时健康态，不自动重启。" />
        )}

        <Descriptions column={1} size="small" items={[
          { key: 'e', label: '所属环境', children: `${env.name}${env.url ? ` · ${env.url}` : ''}` },
          { key: 'v', label: '线上版本', children: <span className="mono">{svc?.version || env.version || '—'}</span> },
          { key: 'img', label: '镜像/位置', children: <span className="mono" style={{ overflowWrap: 'anywhere' }}>{svc?.image || env.target || '—'}</span> },
          ...(svc?.managed ? [{
            key: 'diff', label: '与主线相比',
            children: svc.need === false ? '已是最新' : [
              svc.behind ? `落后 ${svc.behind} 个提交` : null,
              svc.drift?.length ? `${svc.drift.length} 个开关漂移（${svc.drift.join('、')}）` : null,
            ].filter(Boolean).join(' · ') || '暂无对比数据',
          }] : []),
          ...(svc?.avoid?.length ? [{ key: 'av', label: '避让窗口', children: svc.avoid.join('、') }] : []),
        ]} />

        <Tabs
          size="small"
          items={[
            {
              key: 'deploy',
              label: `部署日志与时间轴 (${ownRels.length})`,
              children: (
                <div className="stack" style={{ gap: 10 }}>
                  {ownRels.length > 0 && (
                    <div className="picks">
                      {ownRels.slice(0, 5).map((r) => (
                        <button type="button" key={r.id} aria-pressed={r.id === shownRel?.id} onClick={() => setPickedRelId(r.id)}>
                          <span className="mono">{r.id}</span>
                          <ReleaseTag status={r.status} />
                          <span className="mono muted">{r.version}</span>
                          <span className="muted">{day(r.updatedAt)} {clock(r.updatedAt).slice(0, 5)}</span>
                        </button>
                      ))}
                    </div>
                  )}
                  {shownRel && live
                    ? <ReleaseLog key={shownRel.id} id={shownRel.id} />
                    : <div className="empty">{ownRels.length ? '连接本机平台服务后实时查看步骤与审计日志' : '该服务尚未通过平台部署过'}</div>}
                </div>
              ),
            },
            {
              key: 'pods',
              label: 'Pod 与容器日志',
              children: (
                <PodLogsPanel
                  key={`${env.id}:${node.serviceName}`}
                  project={env.project}
                  envKey={env.id.slice(env.project.length + 1)}
                  service={node.serviceName}
                />
              ),
            },
          ]}
        />
      </div>
    )
  }

  // === 情况 2：选中产线工位（Source / Build / Gate / Smoke / Rollback）或默认展示当前最新部署 ===
  const rel = node ? releases.find((r) => r.id === node.releaseId) ?? envRels[0] : focus ?? envRels[0]

  return (
    <div className="df-console-body">
      <div className="between" style={{ alignItems: 'flex-start', flexWrap: 'nowrap' }}>
        <div className="stack" style={{ gap: 4 }}>
          <div className="meta">
            <span className="mono">{node?.tag ?? 'PIPELINE'}</span>
            {rel && <ReleaseTag status={rel.status} />}
          </div>
          <div className="wb-insp-title">{node?.title ?? `${env.name} 实时部署控制台`}</div>
        </div>
        {rel && live && <Link to="/release/$id" params={{ id: rel.id }} className="muted" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>全屏日志 →</Link>}
      </div>

      {rel ? (
        <>
          {rel.status === '待批准' && <div className="muted">发布尚未完成，由主会话处理</div>}

          <MigrationNotice migrations={rel.migrations} before={rel.before} />

          <Descriptions column={1} size="small" items={[
            { key: 'id', label: '发布单', children: <span className="mono">{rel.id} · {rel.version}</span> },
            { key: 'c', label: '提交变更', children: <span className="mono">{rel.rollbackTo?.version ?? '基线'} → {rel.commit}</span> },
            ...(rel.topics?.length ? [{
              key: 'tp', label: '需求主题',
              children: <span className="marks">{rel.topics.map((tid) => {
                const tp = milestones.find((m) => m.id === tid)
                return <Mark key={tid} tone="accent">{tid}{tp ? ` ${tp.name}` : ''}</Mark>
              })}</span>,
            }] : []),
            { key: 'svc', label: '涉及服务', children: rel.services?.length ? rel.services.join('、') : env.name },
            { key: 'by', label: '发起方', children: rel.by ?? '平台' },
            { key: 'rb', label: '回退版本', children: rel.rollbackTo?.version ?? '—' },
          ]} />

          {live ? <ReleaseLog key={rel.id} id={rel.id} /> : (
            <div className="muted" style={{ fontSize: 12 }}>
              画布上的服务和工位节点显示对应线上版本，连接平台后可查看实时日志。
            </div>
          )}
        </>
      ) : (
        <Alert type="info" showIcon title="该环境尚未产生发布单"
          description="服务版本与运行状态可在画布上的应用节点查看。" />
      )}
    </div>
  )
}
