import { Link } from '@tanstack/react-router'
import { Alert, App, Button, Descriptions, Tabs } from 'antd'
import { useState } from 'react'
import type { FactoryNodeSpec } from './deploy-graph'
import { RELEASE, SERVICE, canApprove, clock, day, needsUserApproval, type Environment, type Release } from './model'
import { send } from './live'
import { Mark, useAct } from './parts'
import { PodLogsPanel } from './pod-logs'
import { DeployDialog, ReleaseLog, RollbackDialog } from './pages/services'
import { live, store, useStore } from './store'

const BUSY = ['准备中', '待批准', '部署中', '退回中']

/** 部署产线画布右侧固定 2D 运维控制台：选中工位或应用机柜后实时展示线上版本、实时滚动日志、部署与回滚操作 */
export function DeployFactoryConsole({
  env, node, focus, onApproveModal, onRollbackModal,
}: {
  env: Environment
  node?: FactoryNodeSpec
  /** URL 指定的发布单，未选节点时代替最新一单 */
  focus?: Release
  onApproveModal: (r: Release) => void
  onRollbackModal: (r: Release) => void
}) {
  const { releases, tasks, milestones, connected } = useStore()
  const act = useAct()
  const { message } = App.useApp()
  const [deploySvc, setDeploySvc] = useState<string[]>()
  const [rbTarget, setRbTarget] = useState<Release>()
  const [pickedRelId, setPickedRelId] = useState<string>()

  const envRels = releases
    .filter((r) => r.env === env.id && r.status !== '已取消')
    .sort((a, b) => Number(b.id.slice(4)) - Number(a.id.slice(4)))

  // === 情况 1：选中具体应用服务或第三方基建机柜 ===
  if (node && (node.kind === 'service' || node.kind === 'infra') && node.serviceName) {
    const svc = env.services?.find((s) => s.name === node.serviceName)
    const ownRels = envRels.filter((r) => svc?.whole || r.services?.includes(node.serviceName!))
    const shownRel = ownRels.find((r) => r.id === pickedRelId) ?? ownRels[0] ?? envRels[0]
    const holding = ownRels.find((r) => r.status === '已上线' || r.status === '观察中')
    const busy = ownRels.find((r) => BUSY.includes(r.status))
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
          <div className="between" style={{ justifyContent: 'flex-start' }}>
            {live && (
              <Button size="small" type={svc.need ? 'primary' : 'default'} disabled={!connected || Boolean(busy)}
                onClick={() => setDeploySvc(svc.whole ? [] : [svc.name])}>
                {busy ? busy.status : `发布 ${svc.name}`}
              </Button>
            )}
            {holding?.rollbackTo && !busy && (
              <Button size="small" danger disabled={!connected}
                onClick={() => (live ? setRbTarget(holding) : onRollbackModal(holding))}>
                回退至 {holding.rollbackTo.version}
              </Button>
            )}
          </div>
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
            ].filter(Boolean).join(' · ') || '可触发部署',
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
                          <Mark tone={RELEASE[r.status]}>{r.status}</Mark>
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
        {deploySvc && <DeployDialog env={env} services={deploySvc} onClose={() => setDeploySvc(undefined)} />}
        {rbTarget && <RollbackDialog r={rbTarget} onClose={() => setRbTarget(undefined)} />}
      </div>
    )
  }

  // === 情况 2：选中产线工位（Source / Build / Gate / Smoke / Rollback）或默认展示当前最新部署 ===
  const rel = node ? releases.find((r) => r.id === node.releaseId) ?? envRels[0] : focus ?? envRels[0]
  const canDoApprove = rel && canApprove(rel, tasks, releases)
  const canDoRollback = rel && rel.rollbackTo && (rel.status === '已上线' || rel.status === '观察中' || rel.status === '部署失败' || rel.status === '退回失败')

  return (
    <div className="df-console-body">
      <div className="between" style={{ alignItems: 'flex-start', flexWrap: 'nowrap' }}>
        <div className="stack" style={{ gap: 4 }}>
          <div className="meta">
            <span className="mono">{node?.tag ?? 'PIPELINE'}</span>
            {rel && <Mark tone={RELEASE[rel.status]}>{rel.status}</Mark>}
          </div>
          <div className="wb-insp-title">{node?.title ?? `${env.name} 实时部署控制台`}</div>
        </div>
        {rel && live && <Link to="/release/$id" params={{ id: rel.id }} className="muted" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>全屏日志 →</Link>}
      </div>

      {rel ? (
        <>
          <div className="between" style={{ justifyContent: 'flex-start' }}>
            {canDoApprove && (
              <Button size="small" type="primary" disabled={!connected}
                onClick={() => (live ? act(async () => {
                  const left = await store.deploy(rel.id)
                  if (left.length) message.warning(`还缺 ${left.length} 项，不能部署`)
                  else message.success('已批准并开始部署')
                }) : onApproveModal(rel))}>
                {!node && focus ? '批准部署' : '批准并上线'}
              </Button>
            )}
            {rel.status === '待批准' && live && (
              <Button size="small" disabled={!connected} onClick={() => act(() => send('release_cancel', { release: rel.id }), '已取消')}>
                取消发布
              </Button>
            )}
            {canDoRollback && (
              <Button size="small" danger disabled={!connected}
                onClick={() => (live ? setRbTarget(rel) : onRollbackModal(rel))}>
                回退至 {rel.rollbackTo!.version}
              </Button>
            )}
          </div>

          {!!rel.migrations?.length && (
            <Alert type="warning" showIcon title={`包含 ${rel.migrations.length} 个数据库迁移（强制人工批准）`}
              description={<>{rel.migrations.map((m) => <div key={m} className="mono">{m}</div>)}<div>先全量备份再迁移；回滚仅恢复应用镜像。</div></>} />
          )}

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
            { key: 'by', label: '触发方式', children: `${rel.by ?? '平台'} · ${rel.auto ? (needsUserApproval(env) ? '用户已批准' : '纯代码自动放行（CD）') : rel.approver === 'user' ? '人工审批闸门' : '主会话可批准'}` },
          ]} />

          {live ? <ReleaseLog key={rel.id} id={rel.id} /> : (
            <div className="muted" style={{ fontSize: 12 }}>
              点击上方画布服务或工位节点可查看对应线上版本；完整审批弹窗与日志在真实后台实时流式推送。
            </div>
          )}
          {rbTarget && <RollbackDialog r={rbTarget} onClose={() => setRbTarget(undefined)} />}
        </>
      ) : (
        <Alert type="info" showIcon title="该环境尚未产生发布单"
          description="点击画布上的任意托管应用卡片即可单服务部署，或在 /topics 需求主题画布完成集成合入后自动触发全链路发布。" />
      )}
    </div>
  )
}
