# 部署配置

写在 `projects/<项目>/project.yaml`。改动后需要用户重新确认信任，看板会显示改了什么。

## 单独部署一个服务

看板的“部署”页列出每个环境的全部服务：现网版本、是否正常、落后主线几个提交、最近一次部署。没有配置构建方式的组件（数据库、缓存等）也会列出，只能看状态。

- **在看板部署**：点服务后面的“部署”，先看清要更新的提交、开关、数据库迁移和测试情况，确认后自动完成测试、构建和部署，不需要再批准。
- **用命令部署**：`ap services 项目` 看清单，`ap release 项目 环境 --service 服务 --deploy` 部署一个，`ap rel REL-编号 --wait` 等结果。`--deploy` 用于有权批准的情况。
- **看日志**：点“部署日志”，左边是步骤，右边是日志。运行中自动跟到最新一步，也可以回看前面的步骤。
- **退回**：只恢复那次部署更新的服务。之后又单独更新过的服务不受影响。

同一服务同时只能有一次部署。K8s 里不同服务的部署可以同时准备，按顺序更新现网。Docker 和自己的命令每次只能部署一个。

## 流程

```text
ap release 项目 环境
  选择：没写 --service 时，只选和现网相比有改动的服务
  准备：由主会话启动，不需要用户批准。取出提交 → 测试（同一提交已通过则复用）→ 检查目标并记录现网 → 构建镜像
  批准：生产环境按 approve 由用户或主会话批准（ap deploy REL-编号 --wait）；其他环境直接继续
  部署：复核镜像和现网 → 部署前命令 → 有数据库迁移时先备份再迁移 → 更新镜像和开关 → 健康检查 → 冒烟测试
  失败：现网已改动时自动退回，再检查一次；还没改动时直接停止
```

用户在部署页看时间线：每一步的开始时间、用时、谁操作的。运行中可以看实时日志，结束后看保存的完整日志。

同一提交的测试通过后，即使构建失败，再次准备时也不重复测试。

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

`prepare` 在刚取出的代码目录里执行，可以生成 Dockerfile 或加入不入库的本机文件，再用 `file` 引用。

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
| `production: true` | 须经批准，必须有 `health`，提交必须已合入主分支 |
| `approve: agent` | 生产环境由主会话批准和退回，默认是 `user`。包含数据库迁移时仍须用户批准 |
| `services` | 这个环境要构建的服务。只更新配置的环境写 `[]`。K8s 用 `workloads` |
| `migrate` | 数据库迁移，见下方 |
| `after: staging` | 同一提交须先在该环境部署成功，并使用同一份镜像 |
| `before` | 部署前的命令，如备份。失败时不会改动现网 |
| `smoke` | 部署后的检查，可用 `cmd` 或平台测试框架 `use: playwright` |
| `block_paths` | 这些文件有改动时拒绝部署，例如 K8s 清单。手工处理后用 `--handled "怎么处理的"` 继续，这次改由用户批准 |
| `also` | 平台不部署、但要在服务清单里显示的 Docker 容器，写成 `{ 名称: 容器名 }` |
| `avoid` | 不能部署的时间段，按本机时间 |
| `on_failure: stop` | 失败时停下等用户处理，不自动退回 |

## 数据库迁移

```yaml
    migrate:
      paths: ["sql/*.sql"]   # 这些文件有改动就算包含迁移
      image: api             # 迁移用到的镜像，会一起部署，可省略
      avoid: ["19:15-20:30"] # 可省略
      before: [{ name: 备份, cmd: [bash, backup.sh] }]
      run: [{ name: 迁移, cmd: [bash, migrate.sh] }]
```

- 没有迁移文件改动时，这些步骤不会出现。
- 有迁移时一律由用户批准，页面会列出文件名。
- 顺序是备份、再次确认时间段、迁移、更新服务。备份失败时不会改动现网。
- 服务更新失败时只退回镜像和开关，**数据库改动会保留**，所以迁移必须兼容旧版本。
- 平台重启后会重新执行中断的步骤，迁移命令须能重复执行。
