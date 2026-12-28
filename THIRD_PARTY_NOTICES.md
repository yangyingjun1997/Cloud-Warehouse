# 第三方组件与素材说明

本仓库使用以下第三方软件和素材。发布源码或二进制分发物前，请以各依赖实际附带许可证为准，并保留相应版权和许可声明。

## Python 依赖

| 组件 | 许可证（以实际版本为准） |
| --- | --- |
| Django | BSD-3-Clause |
| Django REST Framework | BSD-3-Clause |
| django-cors-headers | MIT |
| Pillow | HPND |
| openpyxl | MIT |
| pypinyin | MIT |
| psycopg / psycopg-binary | LGPL-3.0（psycopg3） |
| python-dotenv | BSD-3-Clause |
| qrcode | BSD-3-Clause |
| colorama | BSD-3-Clause |
| gunicorn | MIT |
| PyInstaller（仅打包标签客户端时需要） | GPL-2.0-or-later with bootloader exception（以实际版本为准） |
| pywin32（仅 Windows 标签客户端） | PSF License |

许可证文本可在各上游项目仓库和二进制包中查看。`backend/requirements-lock.txt` 和 `backend/requirements-linux.txt` 固定了本仓库当前使用的版本。

## 前端内置资源

- `backend/apps/common/static/warehouse/vendor/zxing-browser-0.1.5.min.js`：ZXing Browser，许可证文本见同目录 `ZXING-LICENSE.txt`。
- `backend/apps/common/static/warehouse/vendor/htmx-2.0.4.min.js`：htmx，BSD-2-Clause（请以项目上游许可证文本为准）。
- PWA 图标、SVG 站点图标和 `label-logo*.png`：本通用版使用自行绘制的通用仓库图形，不包含原内部系统的公司标识。若替换为第三方 Logo，请确认授权。

## 其他

- 钉钉、Cloudflare Tunnel 等为可选外部集成，相关名称和服务条款归各自权利人所有；本仓库不随附其服务或凭据。
