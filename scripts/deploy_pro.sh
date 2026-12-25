#!/usr/bin/env bash
# 一键部署到远程服务器：同步代码 → 远程 docker compose 构建 → 健康检查
# 配置读仓库根目录 .env（见 .env.example）；默认不同步 .env 到远程，避免多机部署时互相覆盖线上密钥
# 首次部署或明确需要推送本地 .env 时，请显式传入 --sync-env（自动备份远端 .env 并拦截漏配键）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

FORCE_BUILD=false
SYNC_ENV=false
FORCE_SYNC_ENV=false

for arg in "$@"; do
  case "${arg}" in
    --build)
      FORCE_BUILD=true
      ;;
    --sync-env)
      SYNC_ENV=true
      ;;
    --force-sync-env)
      SYNC_ENV=true
      FORCE_SYNC_ENV=true
      ;;
    -h|--help)
      echo "用法: $0 [--build] [--sync-env] [--force-sync-env]"
      echo "  --build           强制重建 Docker 镜像"
      echo "  --sync-env        显式同步本地 .env 到远程（自动备份远端 .env 并拦截缺失的非空键）"
      echo "  --force-sync-env  同 --sync-env，允许移除/清空远端原有非空键（仍会先备份）"
      exit 0
      ;;
    *)
      echo "❌ 未知参数: ${arg}（支持 --build / --sync-env / --force-sync-env）" >&2
      exit 2
      ;;
  esac
done

if [[ ! -f "${ROOT_DIR}/.env" ]]; then
  echo "❌ 缺少 ${ROOT_DIR}/.env，先按 .env.example 填写" >&2
  exit 1
fi

read_env_var() {
  awk -v target="$2" '
    { sub(/\r$/, "") }
    /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
    {
      pos = index($0, "=")
      if (pos == 0) next
      k = substr($0, 1, pos - 1)
      v = substr($0, pos + 1)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", k)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
      sub(/^export[[:space:]]+/, "", k)
      if (v ~ /^"/) {
        sub(/^"/, "", v)
        endq = index(v, "\"")
        if (endq > 0) v = substr(v, 1, endq - 1)
      } else if (v ~ /^\047/) {
        sub(/^\047/, "", v)
        endq = index(v, "\047")
        if (endq > 0) v = substr(v, 1, endq - 1)
      } else {
        if (v ~ /^#/) v = ""
        else sub(/[[:space:]]+#.*$/, "", v)
        gsub(/[[:space:]]+$/, "", v)
      }
      if (k == target) val = v
    }
    END { print val }
  ' "$1"
}

DEPLOY_HOST="$(read_env_var "${ROOT_DIR}/.env" "DEPLOY_HOST")"
DEPLOY_APP_DIR="$(read_env_var "${ROOT_DIR}/.env" "DEPLOY_APP_DIR")"
HOST_PORT="$(read_env_var "${ROOT_DIR}/.env" "HOST_PORT")"
SECRET_PATH="$(read_env_var "${ROOT_DIR}/.env" "SECRET_PATH")"
SECRET_PATH="${SECRET_PATH#/}"
SECRET_PATH="${SECRET_PATH%/}"

REMOTE_HOST="${DEPLOY_HOST:-my-server}"
REMOTE_APP_DIR="${DEPLOY_APP_DIR:-/opt/ai-task-dashboard}"
PORT="${HOST_PORT:-18081}"
HEALTH_PATH="${SECRET_PATH:+/${SECRET_PATH}}/api/v1/health"

extract_nonempty_env_keys() {
  awk '
    { sub(/\r$/, "") }
    /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
    {
      pos = index($0, "=")
      if (pos == 0) next
      k = substr($0, 1, pos - 1)
      v = substr($0, pos + 1)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", k)
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
      sub(/^export[[:space:]]+/, "", k)
      if (v ~ /^"/) {
        sub(/^"/, "", v)
        endq = index(v, "\"")
        if (endq > 0) v = substr(v, 1, endq - 1)
      } else if (v ~ /^\047/) {
        sub(/^\047/, "", v)
        endq = index(v, "\047")
        if (endq > 0) v = substr(v, 1, endq - 1)
      } else {
        if (v ~ /^#/) v = ""
        else sub(/[[:space:]]+#.*$/, "", v)
      }
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
      if (k != "" && v != "") print k
    }
  ' "$1" | LC_ALL=C sort -u
}

echo "🚀 开始部署 AI Task Dashboard 到 ${REMOTE_HOST}:${REMOTE_APP_DIR} ..."

ssh "${REMOTE_HOST}" "mkdir -p '${REMOTE_APP_DIR}/data'"

if [[ "${SYNC_ENV}" == "true" ]]; then
  REMOTE_HAS_ENV=false
  if ssh "${REMOTE_HOST}" "test -f '${REMOTE_APP_DIR}/.env'"; then
    REMOTE_HAS_ENV=true
  fi

  if [[ "${REMOTE_HAS_ENV}" == "true" && "${FORCE_SYNC_ENV}" == "false" ]]; then
    LOCAL_KEYS="$(extract_nonempty_env_keys "${ROOT_DIR}/.env")"
    REMOTE_KEYS="$(ssh "${REMOTE_HOST}" bash -s -- "${REMOTE_APP_DIR}/.env" <<'REMOTE_EOF'
awk '
  { sub(/\r$/, "") }
  /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
  {
    pos = index($0, "=")
    if (pos == 0) next
    k = substr($0, 1, pos - 1)
    v = substr($0, pos + 1)
    gsub(/^[[:space:]]+|[[:space:]]+$/, "", k)
    gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
    sub(/^export[[:space:]]+/, "", k)
    if (v ~ /^"/) {
      sub(/^"/, "", v)
      endq = index(v, "\"")
      if (endq > 0) v = substr(v, 1, endq - 1)
    } else if (v ~ /^\047/) {
      sub(/^\047/, "", v)
      endq = index(v, "\047")
      if (endq > 0) v = substr(v, 1, endq - 1)
    } else {
      if (v ~ /^#/) v = ""
      else sub(/[[:space:]]+#.*$/, "", v)
    }
    gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
    if (k != "" && v != "") print k
  }
' "$1" | LC_ALL=C sort -u
REMOTE_EOF
)"

    if [[ -n "${REMOTE_KEYS}" ]]; then
      DROPPED_KEYS="$(LC_ALL=C comm -23 <(printf '%s\n' "${REMOTE_KEYS}") <(printf '%s\n' "${LOCAL_KEYS}") | sed '/^$/d')"
      if [[ -n "${DROPPED_KEYS}" ]]; then
        echo "❌ 拒绝同步 .env：本地 .env 缺少或清空了远端已有的非空配置项：" >&2
        while IFS= read -r k; do
          [[ -n "${k}" ]] && printf '   - %s\n' "${k}" >&2
        done <<< "${DROPPED_KEYS}"
        echo "请先将上述键补齐到本地 .env，或确需删除时改用 --force-sync-env。" >&2
        exit 1
      fi
    fi
  fi

  if [[ "${REMOTE_HAS_ENV}" == "true" ]]; then
    ssh "${REMOTE_HOST}" "set -e; mkdir -p \"\${HOME}/backup\"; BAK=\"\${HOME}/backup/ai-task-dashboard.env.bak.\$(date +%Y%m%d_%H%M%S)\"; cp -p '${REMOTE_APP_DIR}/.env' \"\${BAK}\"; chmod 600 \"\${BAK}\"; echo \"🛟 已备份远端 .env 到 \${BAK}\""
  fi

  echo "🔐 同步 .env 到远端..."
  rsync -avz "${ROOT_DIR}/.env" "${REMOTE_HOST}:${REMOTE_APP_DIR}/.env"
  ssh "${REMOTE_HOST}" "chmod 600 '${REMOTE_APP_DIR}/.env'"
else
  if ! ssh "${REMOTE_HOST}" "test -f '${REMOTE_APP_DIR}/.env'"; then
    echo "❌ 远程缺少 ${REMOTE_APP_DIR}/.env；首次部署或需要推送配置时请显式执行：./scripts/deploy_pro.sh --sync-env" >&2
    exit 1
  fi
fi

echo "📦 同步代码（默认保留远端 .env）..."
# --delete 清掉本地已删除的文件；被 exclude 的路径（含 .env 与 data/）不会被覆盖或删除
rsync -avz --delete \
  --exclude '.env' --exclude '.env.local' --exclude '.env.bak*' \
  --exclude 'data' --exclude '__pycache__' --exclude '.git' --exclude '.venv' \
  --exclude 'tests' --exclude '.idea' \
  "${ROOT_DIR}/" "${REMOTE_HOST}:${REMOTE_APP_DIR}/"

echo "🐳 远程更新容器 (端口: ${PORT})..."
# 代码目录已通过 volumes 挂载；仅在依赖/Dockerfile 变更、无本地镜像或指定 --build 时重建镜像
ssh "${REMOTE_HOST}" "set -e; cd '${REMOTE_APP_DIR}'; \
  HASH=\$(cat Dockerfile backend/requirements.txt | tr -d '\r' | sha256sum | awk '{print \$1}'); \
  OLD_HASH=\$(cat data/.image_deps_hash 2>/dev/null || true); \
  IMAGE_ID=\$(docker compose images -q ai-task-dashboard 2>/dev/null || true); \
  if [ '${FORCE_BUILD}' = 'true' ] || [ -z \"\${IMAGE_ID}\" ] || [ \"\${HASH}\" != \"\${OLD_HASH}\" ]; then \
    echo '🔨 检测到依赖/镜像变化，执行重建...'; \
    docker compose up -d --build; \
    printf '%s' \"\${HASH}\" > data/.image_deps_hash; \
  else \
    echo '⚡ 依赖未变，复用现有镜像快速更新/重启...'; \
    OLD_CID=\$(docker compose ps -q ai-task-dashboard 2>/dev/null || true); \
    OLD_STARTED=\$( [ -n \"\${OLD_CID}\" ] && docker inspect -f '{{.State.StartedAt}}' \"\${OLD_CID}\" 2>/dev/null || true ); \
    docker compose up -d --no-build; \
    NEW_CID=\$(docker compose ps -q ai-task-dashboard 2>/dev/null || true); \
    NEW_STARTED=\$( [ -n \"\${NEW_CID}\" ] && docker inspect -f '{{.State.StartedAt}}' \"\${NEW_CID}\" 2>/dev/null || true ); \
    if [ -n \"\${OLD_CID}\" ] && [ \"\${OLD_CID}\" = \"\${NEW_CID}\" ] && [ \"\${OLD_STARTED}\" = \"\${NEW_STARTED}\" ]; then \
      docker compose restart ai-task-dashboard; \
    fi; \
  fi"

echo "🩺 健康检查..."
for _ in 1 2 3 4 5; do
  sleep 2
  if ssh "${REMOTE_HOST}" "curl -fsS http://127.0.0.1:${PORT}${HEALTH_PATH}"; then
    echo ""
    echo "🎉 部署完成！"
    exit 0
  fi
done
echo "❌ 健康检查失败，查看日志：ssh ${REMOTE_HOST} 'cd ${REMOTE_APP_DIR} && docker compose logs --tail 50'" >&2
exit 1
