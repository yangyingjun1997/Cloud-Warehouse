#!/usr/bin/env bash
set -Eeuo pipefail

APP_USER=warehouse
APP_DIR=/opt/after-sales-warehouse
BACKEND_DIR="$APP_DIR/current/backend"
ENV_FILE="$BACKEND_DIR/.env"
PYTHON="$APP_DIR/current/venv/bin/python"

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo '请使用 sudo 执行 PostgreSQL 并发专项测试。' >&2
  exit 1
fi
if [[ ! -r "$ENV_FILE" || ! -x "$PYTHON" ]]; then
  echo '未找到服务器环境配置或 Python 虚拟环境。' >&2
  exit 1
fi

db_engine="$(awk -F= '$1 == "DB_ENGINE" {sub(/^[^=]*=/, ""); print; exit}' "$ENV_FILE")"
db_name="$(awk -F= '$1 == "DB_NAME" {sub(/^[^=]*=/, ""); print; exit}' "$ENV_FILE")"
db_user="$(awk -F= '$1 == "DB_USER" {sub(/^[^=]*=/, ""); print; exit}' "$ENV_FILE")"
if [[ "$db_engine" != 'django.db.backends.postgresql' ]]; then
  echo '并发专项只允许在 PostgreSQL 环境运行。' >&2
  exit 1
fi
if [[ ! "$db_name" =~ ^[A-Za-z_][A-Za-z0-9_]*$ || ! "$db_user" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
  echo '数据库名或账号格式不符合安全执行要求。' >&2
  exit 1
fi

test_db="test_${db_name}"
original_createdb="$(runuser -u postgres -- psql -Atqc \
  "SELECT rolcreatedb FROM pg_roles WHERE rolname = '$db_user'")"
if [[ "$original_createdb" != 't' && "$original_createdb" != 'f' ]]; then
  echo '配置中的数据库账号不存在。' >&2
  exit 1
fi

cleanup() {
  # 测试框架退出时可能仍有连接未关闭（Django 的 ThreadPoolExecutor
  # 线程连接、psycopg 连接池等）。先终止残留连接，再带重试地 dropdb：
  # 单次 terminate 与 dropdb 之间有竞态窗口，直接 drop 会偶发
  #   ObjectInUse: database "test_xxx" is being accessed by other users
  # 导致脚本以非零码退出 —— 测试其实已经通过，退出码却让人误判失败。
  local attempt
  for attempt in 1 2 3 4 5; do
    runuser -u postgres -- psql -Atqc \
      "SELECT pg_terminate_backend(pid) FROM pg_stat_activity \
       WHERE datname = '$test_db' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
    if runuser -u postgres -- dropdb --if-exists "$test_db" 2>/dev/null; then
      break
    fi
    sleep 2
  done
  if [[ "$original_createdb" == 'f' ]]; then
    runuser -u postgres -- psql -v ON_ERROR_STOP=1 -c "ALTER ROLE \"$db_user\" NOCREATEDB;" >/dev/null
  fi
}
trap cleanup EXIT

if [[ "$original_createdb" == 'f' ]]; then
  runuser -u postgres -- psql -v ON_ERROR_STOP=1 -c "ALTER ROLE \"$db_user\" CREATEDB;" >/dev/null
fi

echo "将在隔离测试库 $test_db 执行竞态测试；不会连接业务库写入测试数据。"
cd "$BACKEND_DIR"

# 先清掉可能残留的同名测试库，保证本轮从干净状态开始。
runuser -u postgres -- psql -Atqc \
  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity \
   WHERE datname = '$test_db' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
runuser -u postgres -- dropdb --if-exists "$test_db" >/dev/null 2>&1 || true

# 用 --keepdb 让 Django 不要在 teardown 阶段自己 DROP DATABASE。
#
# 原因（2026-12-08 定位）：
#   这批测试用 ThreadPoolExecutor 并发访问数据库。Django 在
#   teardown_databases → destroy_test_db 里直接执行 DROP DATABASE，
#   而此时仍有工作线程的连接未完全释放，PostgreSQL 报
#     database "test_warehouse" is being accessed by other users
#   （实测残留 10~13 个会话）。
#   这个异常发生在测试全部通过之后，会把进程退出码污染成 1，
#   让人误判为「并发测试失败」，也无法接入 CI。
#   --keepdb 让 Django 跳过 DROP，改由下方 cleanup() 在进程退出后
#   带重试地清理（先 terminate 再 dropdb），既保住退出码，
#   又保证测试库不残留。
TEST_EXIT=0
runuser -u "$APP_USER" -- "$PYTHON" manage.py test \
  apps.accounts.test_postgresql_concurrency \
  apps.workflow.test_postgresql_concurrency \
  apps.common.test_postgresql_concurrency \
  apps.common.test_postgresql_audit_immutability \
  --noinput --keepdb -v 2 || TEST_EXIT=$?

exit "$TEST_EXIT"
