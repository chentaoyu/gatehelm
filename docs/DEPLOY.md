# 部署配置

部署配置在 `projects/<项目>/project.yaml`。主会话运行 `ap project save 项目 文件` 保存，文件名 `-` 表示从标准输入读取。覆盖前会在同目录保留 `project.yaml.bak`。用 `ap project validate 项目` 校验，核对命令后运行 `ap trust 项目 --reason "检查依据"`。信任记录按上次确认的版本列出改动项，单列删除的步骤、改动的命令、缩短的超时和减少的健康检查。恢复旧配置后也要核对信任状态。

`ap clients` 查看客户端。`ap clients --enable claude` 写入受管规则，`ap clients --disable claude` 移除。只更新 `<!-- gatehelm:begin -->` 与 `<!-- gatehelm:end -->` 标记的区块，改动前将原文件保存到同目录的 `<原文件名>.gatehelm.bak`。这些副本仅用于恢复本机文件。Worker 不能执行上述写操作或部署。

## 单独部署一个服务

看板的“部署”页列出每个环境的全部服务：现网版本、是否正常、落后主线几个提交、最近一次部署。没有配置构建方式的组件（数据库、缓存等）也会列出，只能看状态。

- **用命令部署**：`ap services 项目` 看清单，`ap release 项目 环境 --service 服务 --deploy` 部署一个，`ap rel REL-编号 --wait` 等结果。`--deploy` 让平台在准备完成后自动核对部署条件。
- **看日志**：点“部署日志”，左边是步骤，右边是日志。运行中自动跟到最新一步，也可以回看前面的步骤。
- **退回**：主会话用 `ap rollback REL-编号 --reason "原因"` 恢复那次部署更新的服务，用 `ap cancel REL-编号` 取消待批准的部署。之后又单独更新过的服务不受影响。
- **重发**：修好环境后，若占用原版本号的发布单都已回退且提交相同，可用 `ap release 项目 环境 --commit 原提交 --version 原版本号` 重新准备发布。换了提交须用新版本号，自动分配也不会重用已回退的版本号。

同一服务同时只能有一次部署。K8s 里不同服务的部署可以同时准备，按顺序更新现网。Docker 和自己的命令每次只能部署一个。

## 流程

合入前，集成验证只构建目标环境会部署、且本次主线到集成提交的改动命中 `paths` 的服务。省略 `paths` 时任意文件都算。构建按服务顺序执行，首次失败就停止，集成记录写明失败服务，主线保持不变。

集成用带运行编号的一次性标签，不导入集群。成功、失败或取消后只删除本次标签，保留构建缓存。发布准备仍按发布版本构建镜像。

```text
ap release 项目 环境
  选择：没写 --service 时，只选和现网相比有改动的服务
  准备：由主会话启动。取出提交 → 测试（同一提交已通过则复用）→ 检查目标并记录现网 → 构建镜像
  核对：主会话执行 ap deploy REL-编号 --wait，与自动部署核对相同条件
  部署：复核镜像和现网 → 部署前命令 → 执行已声明的数据库迁移 → 更新镜像和开关 → 健康检查 → 冒烟测试
  失败：现网已改动时默认自动退回，再检查一次；还没改动时直接停止
```

用户在部署页看时间线：每一步的开始时间、用时、谁操作的。运行中可以看实时日志，结束后看保存的完整日志。

生产部署及含迁移的部署必须满足以下条件。缺项会写入 `missing`，处理后由主会话重新核对。需要换提交或配置时，先取消并重新准备。

- 提交已通过集成验证并合入。主会话用 `ap topic integrate 主题 --skip-verify --reason "原因"` 跳过时，记录保留“未验证”及原因，该提交不能发到生产。主会话核对任务清单、主线位置和原仓库状态后执行合入。
- 同一提交、同一测试摘要的正式运行须覆盖全量默认档位。项目声明了 `verify_profiles.full` 时，按其中的 `steps` 核对，否则核对全部 `verify` 步骤。部署时按准备阶段选定的运行和卫生检查基线复核步骤定义。试跑或精简运行不能代替缺少的检查。
- 集成只能复用整次通过的运行。发布准备可以复用测试全部通过、随后构建失败的运行。配置 `after` 的环境还要求同一构建在指定环境上线成功，部署时会再次核对镜像标签和 ID。
- 已配置健康检查，当前不在环境、服务或迁移的避让时段，且已记录可回退版本。首次上线将初始状态记作 `baseline`。命令部署须配置基线提交和退回命令，集群保存原镜像，空 Compose 项目可退回未运行状态。配置 `block_paths` 或 `migrate` 时应写明初始提交以识别变化。

高风险改动、迁移和已处理的 `block_paths` 变更会停在“待批准”。这是主会话核对证据的阶段。用 `ap next` 查看下一步，`ap rel REL-编号` 查看证据和缺项。交付后用 `ap report 项目` 汇报。

## 服务：构建什么

```yaml
services:
  web:
    image: my-app            # 不带标签，平台用“提交号-r部署编号”作标签，不覆盖旧镜像
    context: .               # 可省略
    file: Dockerfile         # 可省略，默认 context 下的 Dockerfile
    target: runtime          # 可省略
    args: { KEY: value }     # 构建参数，不能写密钥
    prepare:                 # 构建镜像前的命令，可省略
      - { name: 构建前端, cmd: [pnpm, build] }
    avoid: ["19:15-20:30"]   # 这个服务不能部署的时间段，可省略
    paths: ["src/**"]        # 影响这个服务的文件。没改动时不会被自动选中，可省略
```

`prepare` 在刚取出的代码目录里执行，可以生成 Dockerfile 或加入不入库的本机文件，再用 `file` 引用。集成时也执行这些命令，`AP_COMMIT` 为集成提交，`AP_VERSION` 为提交号前七位，`AP_ENV` 为目标环境，`AP_RELEASE` 为空。

## 环境：部署到哪里

### 本机 Docker（Compose）

```yaml
environments:
  local:
    use: docker
    file: compose.yaml       # 项目里的 Compose 文件
    project: my-app          # Compose 项目名。接管已在运行的服务时，须与原来相同
    env_file: ~/my-app.env   # 可省略，密钥放这里，平台不读取也不记录内容
    url: http://127.0.0.1:8080
    health: { url: "http://127.0.0.1:8080/health", contains: ok, wait_s: 60 }
```

Compose 里用 `image: ${AP_IMAGE_WEB}` 引用平台构建的镜像，变量名是服务名的大写，`-` 换成 `_`。退回不会删除数据卷。

### 本机 K8s

```yaml
  k8s:
    use: kubernetes
    context: docker-desktop  # 必填，不使用当前默认集群
    namespace: my-app
    workloads: { web: [deployment/web, "deployment/worker:容器名"] }
    health: { url: "http://127.0.0.1:30080/health" }
```

只更新已有 Deployment 的镜像和 `settings` 里写明的开关，其他设置保持现网原样，也不支持 StatefulSet。

```yaml
    settings:                # 功能开关。和镜像一次改完，退回时一起恢复。不能写密钥
      deployment/web: { FEATURE_X: "1" }
```

开关改了但代码没改时，这个服务也会被选中。`docker-desktop` 会先把镜像导入节点并核对摘要，再更新。其他本机集群用 `node: 节点容器名` 指定。

### 自己的命令

```yaml
  site:
    use: command
    baseline: 完整提交号      # 现网现在的版本，第一次部署时必填
    deploy: [{ name: 发布, cmd: [bash, deploy.sh] }]
    rollback: [{ name: 退回, cmd: [bash, deploy.sh, --to-previous] }]
```

命令可以读取 `AP_COMMIT`、`AP_PREVIOUS_COMMIT`、`AP_ENV`、`AP_RELEASE`、`AP_BASE_URL` 和 `AP_IMAGE_*`。平台重启后会从中断的步骤重新执行，不能重复执行的命令加 `repeatable: false`。

## 通用选项

| 字段 | 作用 |
| --- | --- |
| `production: true` | 适用上述生产部署条件，必须设置 `health` |
| `approve: agent` | 兼容旧配置。该字段不再参与部署或退回判断 |
| `services` | 这个环境要构建的服务。只更新配置的环境写 `[]`。K8s 用 `workloads` |
| `migrate` | 数据库迁移，见下方 |
| `after: staging` | 同一提交须先在该环境部署成功，并使用同一份镜像 |
| `before` | 部署前的命令，如备份。失败时不会改动现网 |
| `smoke` | 部署后的检查，可用 `cmd` 或平台测试框架 `use: playwright` |
| `block_paths` | 这些文件有改动时拒绝部署，例如 K8s 清单。手工处理后用 `--handled "怎么处理的"` 继续，处理说明记入发布记录 |
| `also` | 平台不部署、但要在服务清单里显示的 Docker 容器，写成 `{ 名称: 容器名 }` |
| `avoid` | 不能部署的时间段，按本机时间 |
| `on_failure: stop` | 失败时停下交由主会话处理，不自动退回 |

## 数据库迁移

```yaml
    migrate:
      paths: ["sql/*.sql"]   # 这些文件有改动就算包含迁移
      image: api             # 迁移用到的镜像，会一起部署，可省略
      avoid: ["19:15-20:30"] # 可省略
      run: [{ name: 迁移, cmd: [bash, migrate.sh] }]
```

- 没有迁移文件改动时，这些步骤不会出现。
- 每个迁移文件都要能对应到已关闭任务的实际改动，发布内容与交付一致，且该提交由另一家模型审查通过。回执列出缺少证据的文件。
- 使用 `ap deploy REL-编号 --migration-rollback yes --wait` 声明可退回。不可退回但不删除或改写数据填 `no`。不可退回且会删除或改写数据填 `destructive`，先在会话里问用户是否备份。得到答复并按答复处理后加 `--backup-discussed`，选择不备份也可继续。
- 默认没有备份，平台不会添加数据库备份步骤。配置了 `migrate.before` 时按顺序执行这些命令，失败就停止。随后重新核对时间段，执行迁移，更新服务。
- 服务更新失败时只退回镜像和开关，**数据库改动会保留**，所以迁移必须兼容旧版本。
- 平台重启后会重新执行中断的步骤，迁移命令须能重复执行。
