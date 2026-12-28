# 资产仓库管理系统

自托管的资产与库存管理系统，覆盖资产/耗材台账、申请审批、出入库、借用归还、盘点、采购、报表、通知与操作审计。

- **后端**：Django 5.2 + Django REST Framework + PostgreSQL（开发可用 SQLite）
- **Web 端**：服务端渲染 + PWA（支持离线操作与移动扫码）
- **部署**：Ubuntu 22.04 + Gunicorn + Nginx + systemd
- **许可**：[MIT](LICENSE)

> 本目录是面向公开场景整理的可配置通用版。默认只预置少量示例基础资料，业务编码规则、二维码规则和品牌信息都可通过环境变量或后台维护。

## 主要能力

| 模块 | 能力 |
| --- | --- |
| 资产/耗材 | 单件资产与耗材双模式、二维码标识、生命周期与统计分析 |
| 出入库 | 申请、审批、预占、借用、领用、归还、调拨、维修与报废 |
| 盘点 | 盘点任务、扫码核对、差异复核与审计留痕 |
| 采购 | 采购申请、订单、到货入库、供应商价格与对账 |
| 报表 | 库存分布、呆滞库存、采购汇总和 CSV 导出 |
| 通知 | 站内通知；钉钉为可选集成，不配置则只使用站内通知 |
| 安全 | 登录限流、账号会话管理、API 令牌、操作审计与不可变审计日志 |
| 部署 | 可选 Ubuntu 部署脚本、备份/恢复/回滚与健康检查 |

## 快速开始

### 1. 准备 Python

需要 Python 3.12。建议使用虚拟环境：

```bash
python -m venv .venv
# Linux/macOS
source .venv/bin/activate
# Windows
# .venv\Scripts\activate
pip install -r backend/requirements.txt
```

### 2. 配置环境变量

```bash
cp backend/.env.example backend/.env
```

开发环境最小配置见 `backend/.env.example`。生产环境至少设置强随机 `SECRET_KEY`、明确的 `ALLOWED_HOSTS` 和 PostgreSQL 连接信息。不要把真实口令提交到仓库。

### 3. 初始化数据库和账号

```bash
cd backend
python manage.py migrate
python manage.py createsuperuser
python manage.py bootstrap_roles
python manage.py runserver
```

打开：

- Web 工作台：<http://127.0.0.1:8000/>
- 健康检查：<http://127.0.0.1:8000/health/>
- 管理后台：<http://127.0.0.1:8000/admin/>

## 通用化配置

### 资产编号、外部编码与二维码

所有编码入口共用 `backend/apps/inventory/code_rules.py` 的规则。可用环境变量覆盖默认值：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `ASSET_SYSTEM_PREFIX` | `AST` | 系统永久编号前缀 |
| `ASSET_SYSTEM_WIDTH` | `8` | 永久编号流水位数 |
| `ASSET_QR_PREFIX` | `WMS2` | 二维码载荷前缀 |
| `ASSET_QR_OBJECT_TYPE` | `A` | 二维码对象类型 |
| `ASSET_CODE_PREFIXES` | `SC-,DZSB-,ZSB-,QTZC-` | 允许的资产编码前缀 |
| `ASSET_ADMIN_CODE_PREFIXES` | `DZSB-,ZSB-,QTZC-` | 其中外部/行政编码允许的前缀 |
| `ASSET_SN_PLACEHOLDERS` | `无,未知,-,--,暂无,无SN,N/A,NA,NONE,NULL` | 不能当作序列号提交的占位词 |
| `ASSET_IDENTIFIER_ISSUER` | `资产管理系统` | 系统识别码签发方显示名 |

型号资料中的 `sc_prefix` / `sc_serial_width` 用于按型号生成组织自编号。新安装默认不包含任何真实组织型号或前缀，管理员应在基础资料中自行维护。

> 修改系统永久编号前缀或位数后，新建资产会使用新格式；已有资产的编号不会被改写。

### 品牌与通知

系统名称、副标题和 Logo 可在“系统设置”中维护。`SiteSettings` 的默认名称为“资产仓库”。通知标题也会跟随站点名称。

### 可选集成

- 钉钉通知：按需配置 `DINGTALK_*` 环境变量，未配置时仍可使用站内通知。
- 标签打印客户端：位于 `tools/label_printer_client/`，纸张、打印机和服务器地址均可按现场修改；它是可选的独立客户端。
- Cloudflare/临时隧道相关脚本属于部署示例，不是通用安装的必需组件。

## 数据库与迁移

本地开发默认使用 SQLite。生产建议 PostgreSQL，并至少在 PostgreSQL 上运行一遍测试，因为部分并发和锁语义只有 PostgreSQL 才会暴露。

```bash
cd backend
python manage.py test --noinput
```

默认迁移只包含通用示例数据：设备类型、三个示例厂商和六个示例型号。真实业务编码前缀、型号映射、供应商/客户和资产资料需要由使用方自行维护。

## 生产部署（Ubuntu 22.04）

部署脚本位于 `deploy/ubuntu22/`，默认安装目录为 `/opt/asset-warehouse`，配置目录为 `/srv/asset-warehouse`。部署前请阅读脚本并先做数据库快照：

```bash
sudo bash deploy/ubuntu22/preflight.sh
sudo bash deploy/ubuntu22/install.sh --host <SERVER_IP>
```

生产环境不要把 `.env.example` 原样复制到公网，也不要设置 `ALLOWED_HOSTS=*`、`DEBUG=1` 或 `CORS_ALLOW_ALL_ORIGINS=1`。一次性的旧台账导入工具和内部运维脚本不在本通用版中。

## 项目结构

```text
backend/                  Django 服务端
  apps/accounts/          用户、权限与认证
  apps/common/            审计、站点设置、共享能力
  apps/inventory/         资产、耗材、盘点、采购、基础资料
  apps/notifications/     站内与可选外部通知
  apps/workflow/          申请、审批、出入库、红冲
  templates/              服务端渲染模板
  warehouse_backend/      Django 配置
deploy/ubuntu22/          Ubuntu 部署脚本和 systemd/Nginx 示例
tools/                    开发、测试与可选客户端工具
```

## 贡献与安全

- 贡献前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。
- 安全问题请按 [SECURITY.md](SECURITY.md) 私下报告，不要在公开 issue 中贴密钥或生产数据。
- 提交前至少运行：

```bash
cd backend
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test --noinput
cd ..
git diff --check
```

## 许可证

MIT License，见 [LICENSE](LICENSE)。
