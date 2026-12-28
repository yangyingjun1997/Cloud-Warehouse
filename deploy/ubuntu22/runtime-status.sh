#!/usr/bin/env bash
set -Eeuo pipefail

services=(
  postgresql
  nginx
  asset-warehouse
  asset-warehouse-low-stock-summary.timer
  asset-warehouse-return-reminder.timer
  asset-warehouse-reservation-expiry.timer
  asset-warehouse-backup.timer
  asset-warehouse-health.timer
  asset-warehouse-consistency.timer
  asset-warehouse-security-cleanup.timer
  asset-warehouse-dingtalk-outbox.timer
)

echo '=== 资产仓库运行状态 ==='
echo "主机：$(hostname)"
echo "时间：$(date --iso-8601=seconds)"
echo

echo '--- systemd 服务 ---'
for service in "${services[@]}"; do
  if systemctl cat "$service" >/dev/null 2>&1; then
    printf '%-48s active=%-10s enabled=%s\n' \
      "$service" \
      "$(systemctl is-active "$service" 2>/dev/null || true)" \
      "$(systemctl is-enabled "$service" 2>/dev/null || true)"
  else
    printf '%-48s 未安装\n' "$service"
  fi
done
echo

echo '--- 监听端口 ---'
ss -lntp 2>/dev/null | grep -E ':(80|443|5432|8000)[[:space:]]' || echo '未发现仓库相关监听端口。'
echo

echo '--- 版本 ---'
printf 'Python: '; /opt/asset-warehouse/current/venv/bin/python --version 2>/dev/null || echo '未安装'
printf 'Django: '; /opt/asset-warehouse/current/venv/bin/python -m django --version 2>/dev/null || echo '未安装'
printf 'Gunicorn: '; /opt/asset-warehouse/current/venv/bin/python -m gunicorn --version 2>/dev/null || echo '未安装'
printf 'Nginx: '; nginx -v 2>&1 || true
printf 'PostgreSQL client: '; psql --version 2>/dev/null || echo '未安装'
if [[ -r /opt/asset-warehouse/current/release-info ]]; then
  echo '当前应用发布：'
  sed -e 's/^/  /' /opt/asset-warehouse/current/release-info
else
  echo '当前应用发布：未记录'
fi
echo

echo '--- 健康检查 ---'
curl --silent --show-error --max-time 5 http://127.0.0.1/health/ || true
echo
echo

echo '--- 已登记的 Web 入口 ---'
ENV_FILE=/srv/asset-warehouse/app.env
if [[ -r "$ENV_FILE" ]]; then
  awk -F= 'index($0, "ALLOWED_HOSTS=") == 1 { print $2 }' "$ENV_FILE" | tr ',' '\n' | sed -e '/^$/d' -e 's/^/  /'
else
  echo '未找到应用配置，无法读取已登记入口。'
fi
echo

echo '--- 下次低库存汇总 ---'
systemctl list-timers asset-warehouse-low-stock-summary.timer --no-pager 2>/dev/null || true
echo
echo '--- 下次归还提醒 ---'
systemctl list-timers asset-warehouse-return-reminder.timer --no-pager 2>/dev/null || true
echo
echo '--- 下次预约过期处理 ---'
systemctl list-timers asset-warehouse-reservation-expiry.timer --no-pager 2>/dev/null || true
echo
echo '--- 下次备份与健康检查 ---'
systemctl list-timers asset-warehouse-backup.timer asset-warehouse-health.timer --no-pager 2>/dev/null || true
echo
echo '--- 下次数据一致性检查 ---'
systemctl list-timers asset-warehouse-consistency.timer --no-pager 2>/dev/null || true
systemctl list-timers asset-warehouse-security-cleanup.timer --no-pager 2>/dev/null || true
systemctl list-timers asset-warehouse-dingtalk-outbox.timer --no-pager 2>/dev/null || true
echo
echo '--- 最近一次健康检查 ---'
systemctl status asset-warehouse-health.service --no-pager -l 2>/dev/null || true
echo
echo '--- 最近一次数据一致性检查 ---'
systemctl status asset-warehouse-consistency.service --no-pager -l 2>/dev/null || true
