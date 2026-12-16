---
name: remote-deploy
description: >-
  Use this skill when the user asks to build, push, deploy, update, verify, or
  roll back web_game_v5 Docker images on the remote production server, or when
  performing read-only production health checks and controlled data operations.
---

# 远端服务器部署与运维指南（web_game_v5）

本技能沉淀 `web_game_v5` 通过本地构建 `linux/amd64` Docker 镜像并发布到远端生产服务器的标准流程、验证清单与实战避坑经验。

> **安全边界**：本文件位于 `.agents/skills/`（可能被 Git 追踪），**严禁写入任何 SSH 密码、数据库密码、Token 或其他敏感凭据**。非交互 SSH / SCP 连接统一复用受 `.gitignore` 忽略的本机辅助脚本 `.claude/skills/remote-deploy/remote.sh`（`source` 后使用 `remote_ssh` / `remote_scp` 连接当前主生产机，使用 `old_remote_ssh` / `old_remote_scp` 按需访问旧机），且不得在日志或回复中输出任何凭据。
>
> **生产拓扑概要（2026-12-10 迁服后）**：
> - **当前主生产机**：8 核 / 8 GiB RAM + 4 GiB Swap / 60 GB NVMe 单盘（目录 `/root/code`），主域名 `luanwu.raywish.cn`（`www.luanwu.raywish.cn` 301 至主域名），采用**单层内置 Caddy** 独占 80/443，Compose 编排固定叠加 `-f docker-compose.prod.yml -f docker-compose.redis-runtime.yml`。每日 04:15 自动备份至 `/root/backups/`（`zstd`，保留 2 天）。
> - **旧生产机（预计 `2027-02` 到期失效）**：原应用容器已停用，仅保留内层 `code-caddy-1` 为 `luanwu.top` / `www.luanwu.top` 提供迁服提示页与 5 秒自动跳转至 `https://luanwu.raywish.cn`（外层同机站点不受影响）。2027 年 2 月失效前若需继续保留 `luanwu.top` 跳转，应提前切换 `luanwu.top` 解析。

---

## 一、发布前只读检查

1. **本地代码与配置核对**：
   - `git status --short`、`git log -1 --oneline`
   - 运行本次改动相关 `pytest` 套件与 `python3 manage.py check`
   - 若修改了 Tailwind / `src/input.css`：先执行 `npm run build:css`（`Dockerfile` 不执行前端构建）
   - 若修改了 JS：执行 `node --check <file>`
2. **远端现状与回滚点核对（只读）**：
   ```bash
   source .claude/skills/remote-deploy/remote.sh
   remote_ssh 'docker images --format "{{.Repository}}:{{.Tag}}\t{{.ID}}\t{{.CreatedAt}}\t{{.Size}}" | head -20'
   remote_ssh "grep -E '^(WEBGAME_IMAGE|DJANGO_RUN_MIGRATIONS|DJANGO_COLLECTSTATIC|DJANGO_SYNC_GUEST_TEMPLATES|CADDY_SITE_ADDRESS)=' /root/code/.env.docker"
   remote_ssh 'docker inspect code-web-1 --format "{{index .Config.Labels \"com.docker.compose.project.config_files\"}}"'
   remote_ssh 'df -h / /data 2>/dev/null; cd /root/code && docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml ps'
   remote_ssh 'cd /root/code && docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml exec -T web python manage.py showmigrations | grep "\[ \]" || echo NO_UNAPPLIED'
   ```
   - 记录当前运行中的 `WEBGAME_IMAGE` 作为**回滚镜像**。
   - 核对 `docker inspect` 中的 Compose 配置文件清单，避免漏掉额外叠加文件（当前主生产机包含 `docker-compose.prod.yml` 与 `docker-compose.redis-runtime.yml`）。
   - **虚拟玩家 V2 `policy_checksum` 变更预检（必查）**：当本次改动涉及 `data/virtual_players.yaml` 或 `gameplay/services/virtual_player_core/` 时，发布前必须对比本地新代码与线上 `BotPolicyRelease` 的 `policy_checksum`：
     ```bash
     # 本地预期新 checksum
     python3 manage.py shell -c 'from gameplay.services.virtual_player_core.config import load_virtual_player_v2_config; print("LOCAL:", load_virtual_player_v2_config().policy(2).checksum)'
     # 线上当前 checksum 与 routing revision（只读）
     remote_ssh 'cd /root/code && docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml exec -T web python manage.py shell -c "from gameplay.models import BotPolicyRelease, BotRuntimeRoutingState; print(\"PROD_RELEASE:\", list(BotPolicyRelease.objects.values(\"version\", \"checksum\"))); print(\"PROD_ROUTING:\", list(BotRuntimeRoutingState.objects.values(\"revision\", \"bootstrap_mode\", \"maintenance_mode\", \"pause_reason\")))"'
     ```
     若两者不同且线上处于 `v2_active`，**严禁仅重启容器了事**，必须在下方第 3 节按计划暂停 -> 迁移/重建 -> `align_virtual_player_policy` -> 恢复 `v2_active` 的原子流程完成对齐。
3. **高风险操作确认**：
   - 在执行线上镜像替换、容器重建或数据库写入前，必须向用户清晰说明新旧镜像 tag、涉及服务、迁移/数据改动与回滚方案，获得明确确认后再动手。

---

## 二、本地构建与传输加载

镜像 tag 统一按日期递增（如 `webgame:update-YYYYMMDD-1`、`webgame:update-YYYYMMDD-2`），**禁止覆盖复用旧 tag**。

### 1. 方式选择：全量部署 vs 增量叠加包

| 场景 | 推荐方式 | 判定标准 |
| --- | --- | --- |
| 改了 `Dockerfile` / `requirements*.txt` / 系统依赖或 Python 包 | **必须全量** | 底层镜像或 `/opt/venv` 发生变化，无法复用远端旧镜像基础层 |
| 远端没有与本地同源的基线镜像，或怀疑镜像内容不一致 | **必须全量** | 远端基线镜像既非同一全量 `Id`，也非经校验的同源增量镜像（或基础 OS/venv 层不一致） |
| 大批量新增/替换 `data/images/` 等大体积静态素材 | **推荐全量** | 增量包本身已很大，失去省流优势 |
| 连续增量发布已达 **5～8 次**、或首次/跨大版本部署 | **必须全量** | 压平叠加层数，避免镜像层链过深 |
| 仅改应用代码/模板/YAML 配置/少量静态文件（不改依赖与 `Dockerfile`）且远端基线同源 | **可用增量包** | 通常仅几十 KB～几 MB，规避 700MB+ 全量包跨境弱网断传；需先核对精确文件差异（含删除文件） |

> **关键原则**：即使走增量包，也必须生成**全新递增 tag**，**绝不覆盖旧 tag**，原基线镜像完整保留用于回滚；若改动包含 Tailwind/CSS（`src/input.css`），须先本地执行 `npm run build:css` 并将编译后的静态 CSS 一并纳入差异清单。

### 2. 方式 A：全量构建与传输加载（标准路径）

1. **构建 `linux/amd64` 镜像**（WSL2 / Docker Desktop 必须显式指定平台）：
   ```bash
   TAG="webgame:update-$(date +%Y%m%d)-1"
   docker buildx build --platform linux/amd64 -t "$TAG" --load /home/daniel/code/web_game_v5
   docker image inspect "$TAG" --format '{{.Id}} {{.Architecture}} {{.Size}}'
   ```
2. **导出到 `/tmp/`、传输并在远端加载后立即清理临时包**：
   ```bash
   TAR="/tmp/webgame_${TAG##*:}.tar.gz"
   docker save "$TAG" | gzip > "$TAR"
   source .claude/skills/remote-deploy/remote.sh
   remote_scp "$TAR" "${REMOTE_USER}@${REMOTE_HOST}:${REMOTE_DIR}/"
   rm -f "$TAR"
   remote_ssh "cd ${REMOTE_DIR} && docker load -i webgame_${TAG##*:}.tar.gz && rm -f webgame_${TAG##*:}.tar.gz"
   ```
   - 必须核对 `docker load` 输出的**完整镜像名**与下一步写入 `.env.docker` 的 `WEBGAME_IMAGE` 完全一致。

### 3. 方式 B：增量叠加构建（仅应用层小改动）

1. **核对两端基线同源**：
   - 本地先正常完成 `docker buildx build --platform linux/amd64 -t "$TAG" --load .`，确认依赖层全部 `CACHED`。
   - 核对本地与远端的基线镜像 `BASE_TAG`（即当前线上 `WEBGAME_IMAGE`）底层 OS/venv 层一致，且两端 `BASE_TAG` 满足以下之一：要么 `Id` 完全一致（上次为全量发布），要么远端 `BASE_TAG` 是由上一轮已通过 `sha256sum -c` 校验的增量构建产出（两端 `/app` 内容一致）。
2. **精确枚举 `/app` 文件差异并打增量包**：
   - 对比本地 `BASE_TAG` 与 `TAG` 容器内 `/app` 全量文件 SHA256，产出 `ADDED`、`CHANGED`、`REMOVED` 三份清单。
   - 将 `ADDED + CHANGED` 文件打包为 `/tmp/webgame_delta_<ver>.tar.gz` 并生成对应的 `sha256sum` 校验清单，一并上传到远端。
3. **远端离线构建并逐文件校验**：
   - 临时 `Dockerfile` 以 `FROM <BASE_TAG>` 为基底：
     - 若存在 `REMOVED` 文件：先 `USER root`，执行 `RUN rm -f <已删除文件的 /app/... 路径>`，再切回 `USER appuser`（防止旧层文件残留）。
     - 执行 `COPY --chown=appuser:appuser ctx/ /app/` 覆盖新增与修改文件。
   - 在远端离线 `docker build -t "$TAG"` 后，立即校验：
     - 用 `docker run --rm -i --entrypoint sha256sum "$TAG" -c -` 核对全部增量文件 100% `OK`（若有删除文件，同时验证对应路径已不存在）。
     - 用 `docker image inspect "$TAG"` 确认 `Architecture=amd64`、`User=appuser`、`WorkingDir=/app`、`Entrypoint`/`Cmd` 与基线一致。
   - 校验通过后**立刻清理**本地 `/tmp/` 与远端临时构建目录及压缩包。

---

## 三、备份配置、迁移与重建容器

1. **备份 `.env.docker` 并更新 `WEBGAME_IMAGE`**（单条命令直接传参，不混用可能吞 stdin 的 heredoc）：
   ```bash
   remote_ssh "set -euo pipefail; cd /root/code; cp -a .env.docker .env.docker.bak-\$(date +%Y%m%d%H%M%S); chmod 600 .env.docker*; sed -i 's|^WEBGAME_IMAGE=.*|WEBGAME_IMAGE=${TAG}|' .env.docker; grep '^WEBGAME_IMAGE=' .env.docker; docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml config >/dev/null && echo COMPOSE_CONFIG_OK"
   ```
2. **停后台 → 迁移 → 重建应用容器**：
   - 若虚拟玩家处于 `v2_active`，推荐先用 `prepare_virtual_player_planned_restart --expected-revision <REV> --apply --wait-drain-seconds 30` 打上计划重启围栏并等待在途维护/储备成长排空，再停止后台容器，避免停机中断在途任务。
   ```bash
   remote_ssh "set -euo pipefail; cd /root/code; docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml stop beat worker worker_battle worker_timer worker_timer_scan worker_timer_safety worker_timer_maintenance"

   remote_ssh "set -euo pipefail; cd /root/code; docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml run --rm -T -e DJANGO_COLLECTSTATIC=0 web python manage.py migrate --noinput"

   # 若有门客/任务/物品等模板数据变更，按需执行（或定向更新受影响字段）：
   # remote_ssh "set -euo pipefail; cd /root/code; docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml run --rm -T -e DJANGO_COLLECTSTATIC=0 web python manage.py bootstrap_game_data --skip-images"

   # 若本地与线上虚拟玩家 V2 policy_checksum 发生变化，先 dry-run 再 --apply 原子对齐：
   # remote_ssh "set -euo pipefail; cd /root/code; docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml run --rm -T -e DJANGO_COLLECTSTATIC=0 web python manage.py align_virtual_player_policy --expected-routing-revision <REV> --expected-pause-reason '<REASON>' --expected-policy-checksum <OLD> --target-policy-checksum <NEW> --apply"

   remote_ssh "set -euo pipefail; cd /root/code; docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml up -d --force-recreate --no-deps web worker worker_battle worker_timer worker_timer_scan worker_timer_safety worker_timer_maintenance beat"
   # 若发布前因计划重启或 policy_checksum 对齐暂停了 V2 维护，重启就绪后再恢复 maintenance_mode=v2_active。
   ```
   - **只改应用代码时严禁重建** `db`、`redis`、`redis_runtime`、`caddy`。
   - **严禁使用 `docker compose down -v`** 或随意附加 `--remove-orphans`（生产环境同时运行 `code-redis_runtime-1`，绝不可误删）。

---

## 四、部署后必做验证（6 件套）

```bash
remote_ssh 'set -euo pipefail; cd /root/code;
docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml ps;
docker inspect code-web-1 code-worker-1 code-worker_battle-1 code-worker_timer-1 code-worker_timer_scan-1 code-worker_timer_safety-1 code-worker_timer_maintenance-1 code-beat-1 --format "{{.Name}} image={{.Config.Image}} status={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} restarts={{.RestartCount}} oom={{.State.OOMKilled}}";
docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml exec -T web python -c "import urllib.request, scripts.check_web_readiness as r; print(urllib.request.build_opener(r.NoRedirectHandler()).open(r.build_readiness_request(), timeout=10).read().decode())" && echo WEB_READY_OK;
curl -fsS https://luanwu.raywish.cn/health/live && echo;
# 注意：生产环境启用 HEALTH_CHECK_REQUIRE_INTERNAL，公网访问 /health/ready 返回 404 属预期安全行为，就绪检查以上方容器内环回请求为准。
docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml exec -T web python manage.py showmigrations | grep "\[ \]" || echo NO_UNAPPLIED_MIGRATIONS;
docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml exec -T worker celery -A config inspect ping -t 10'
```

再抽查日志与本次改动功能：
- `docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml logs --tail=60 web`
- `docker compose --env-file .env.docker -f docker-compose.prod.yml -f docker-compose.redis-runtime.yml logs --tail=30 worker_timer_scan worker_timer_safety worker_timer_maintenance beat`
- 核对要点：
  - 全部 8 个应用容器（`web`、`beat`、6 个 `worker*`）镜像均为新 tag，`restarts=0`、`oom=false`，`code-web-1` 为 `healthy`。
  - Celery ping 返回 **6 nodes online**（刚重启头几秒可能出现短暂 `missed heartbeat`，随后应立即恢复并有定时任务 `succeeded`）。
  - `showmigrations` 无 `[ ]` 未应用项；日志无 traceback、manifest 错误或 OOM。
  - 在 `code-web-1` 中用只读 `exec -T web python -c ...` 抽查本次核心业务逻辑或数据变更已真实生效。

---

## 五、实战避坑经验（重要）

1. **`docker compose run` / `exec` 必须带 `-T`，切忌在 `ssh bash -s <<EOF` heredoc 中串联多个命令**：
   - 未加 `-T` 时，`docker compose run --rm` 会抢占并消费掉后续 stdin，导致同一 heredoc 里排在 `migrate` 之后的脚本和 `up -d` 被静默跳过（退出码却仍为 `0`！）。
   - 务必对每条 `docker compose run/exec` 显式加 `-T`，且关键阶段拆分为独立 `remote_ssh` 调用或非 stdin 参数字符串，并检查显式完成标记（如 `echo DEPLOY_RECREATE_DONE`）。
2. **临时容器跳过重复 `collectstatic`**：
   - 远端 `.env.docker` 通常配置了 `DJANGO_COLLECTSTATIC=1`。执行 `run --rm web python manage.py migrate ...` 时应附加 `-e DJANGO_COLLECTSTATIC=0`，避免每个一次性命令都重复执行静态收集，统一由最终 `up -d web` 启动时自动完成一次即可。
3. **已执行迁移的文案/数据微调不会自动重跑**：
   - 如果某条迁移（例如 `0293_custom_guest_dark_swords`）已在上一版上线时应用（`[X]`），后续修改了该迁移文件里的描述文案或配置，`migrate --noinput` 会返回 `No migrations to apply.`。
   - 发布前务必先查远端 `showmigrations`，确认是否需要新建迁移或在发布步骤中做幂等定向字段更新（只改目标字段，不动图标及其他状态）。
4. **不要对 `code-redis_runtime-1` 执行 `--remove-orphans`**：
   - 生产环境通过独立 compose 启用了 `code-redis_runtime-1`，使用 `-f docker-compose.prod.yml` 时 Docker 会输出 `Found orphan containers ([code-redis_runtime-1])` 警告——这是正常现象，切勿加 `--remove-orphans`。
5. **60 GB 小盘镜像与临时包纪律**：
   - 700MB+ 的镜像压缩包放 `/tmp/` 且 `docker load` 成功后立刻删除本地与远端压缩包，避免污染 `git status` 或撑爆 60 GB 根盘。
   - 每次发版验证稳定后，在远端只保留“当前运行 tag + 1 个回滚 tag”，更早历史 `webgame:*` tag 与构建缓存及时 `docker rmi` / `docker builder prune -af`。
6. **单文件 bind mount 修改 Caddyfile 注意 inode**：
   - 替换宿主机 `/root/code/docker/caddy/Caddyfile` 时应原地写入（`cat new > Caddyfile`）或重启 `code-caddy-1`，避免 `cp`/`mv` 切换 inode 后容器内仍读旧文件。
7. **回滚原则**：
   - 将 `.env.docker` 的 `WEBGAME_IMAGE` 改回发布前记录的旧 tag，执行 `up -d --force-recreate --no-deps` 重建 8 个应用容器。
   - 若新版本已执行不可逆数据库迁移，先评估备份恢复，切勿仅切回旧镜像。
8. **生产数据定向操作规范**：
   - 查人时必须同时核对 `manor.pk`、`manor.name`、`user.pk`、`user.username`，谨防同名小号误匹配；先只读列出精确主号并经用户确认（含发放方式与绑定状态），再在事务内复用项目服务函数执行并回查验证。
