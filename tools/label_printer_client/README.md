# 资产标签打印客户端

可选的 Windows 标签打印客户端。仓库服务器不直接连接打印机：网页创建打印作业，客户端定时领取作业并打印，再把结果回报服务器。客户端只需要自身的 API Token，权限仅限打印作业。

客户端支持 Zebra ZT610 的 ZPL 通道，也提供通用 GDI 位图通道；其他打印机请通过“测试打印”确认版式、DPI 和偏移。

## 工作原理

```text
网页勾选资产
   ↓ 创建打印作业（待打印）
仓库服务器
   ↓ 客户端轮询领取
Windows 打印电脑 → 出纸 → 回报结果
```

服务器不直接连接打印机，也无需开放到打印电脑的入站端口。

## 准备

1. 打印电脑装好驱动并可正常打印测试页。
2. 记下打印机名称（控制面板 → 设备和打印机）。
3. 安装 Python 3.10 或更高版本（<https://www.python.org/downloads/>，勾选 Add Python to PATH）。
4. 准备可访问的仓库服务器地址，例如 `http://<SERVER_ADDRESS>`。

## 安装与运行

把 `tools/label_printer_client` 复制到打印电脑，例如 `C:\label-client`：

```bat
cd C:\label-client
pip install -r requirements.txt
python label_client.py --gui
```

首次打开后填写服务器地址、API Token、打印机名称、DPI 和版式。也可以命令行运行：

```bat
python label_client.py --check --server http://<SERVER_ADDRESS>
python label_client.py --server http://<SERVER_ADDRESS> --token <TOKEN> --printer "<PRINTER_NAME>" --dpi 600 --once
```

配置保存在 `%APPDATA%\WarehouseLabelClient\label_client.json`，日志保存在同目录的 `label_client.log`。

### 打包为 exe（可选）

```bat
pip install pyinstaller
python build_exe.py
```

产物为 `dist/WarehouseLabelClient.exe`，打印电脑无需安装 Python。`build_exe.py` 会按当前目录自动定位源码和 Logo。

## 获取 API Token

请使用专用的打印机账号，只授予“标签打印”权限，不要使用管理员账号。令牌在签发时显示一次，系统只保存哈希。

```bash
cd backend
python manage.py shell
```

```python
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group

User = get_user_model()
user, created = User.objects.get_or_create(
    username='label-printer',
    defaults={'is_active': True, 'is_staff': False, 'is_superuser': False},
)
if created:
    user.set_unusable_password()
    user.save()
group = Group.objects.filter(name='warehouse_label_print').first()
if group:
    user.groups.add(group)
```

在系统内为该账号签发 API Token，或在已有管理员账号的界面中生成后只交给打印客户端使用。不要把令牌写进源码或提交到仓库。

## 网络配置

服务器地址可填以下形式：`<SERVER_ADDRESS>`、`<SERVER_ADDRESS>:8000`、`http://<SERVER_ADDRESS>`、`https://<SERVER_ADDRESS>`；域名需要在 `ALLOWED_HOSTS` 中登记（按部署说明运行 `register-host.sh <DOMAIN>`）。

排查连通性：

```bat
python label_client.py --check --server http://<SERVER_ADDRESS>
```

| 现象 | 处理 |
| --- | --- |
| 域名解析失败 | 检查 DNS/hosts 或改用 IP |
| 连接被拒绝/超时 | 检查服务器、Nginx、防火墙和路由 |
| HTTP 400 | 检查 `ALLOWED_HOSTS` 和域名登记 |
| HTTP 401 | 检查是否使用系统签发的 API Token（不是 DRF 默认 Token 表） |
| 内容偏移或过小 | 通过 `--detect-dpi` 或在界面中调整 DPI 和偏移 |
| 中文显示异常 | 检查 Windows 字体 `C:\Windows\Fonts\msyh.ttc` |
| 作业一直“已领取” | 查看 `%APPDATA%\WarehouseLabelClient\label_client.log` |

## 版式与校准

默认按 60×40 mm 整张纸、2×2 四联（每格 30×20 mm）渲染。可在图形界面或配置中调整：

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `dpi` | 600 | 打印机分辨率 |
| `sheet_width_mm` | 60 | 整张纸宽 |
| `sheet_height_mm` | 40 | 整张纸高 |
| `columns` | 2 | 横向小标签数 |
| `rows` | 2 | 纵向小标签数 |
| `gap_mm` | 0 | 标签间隙 |
| `margin_mm` | 0 | 页面边距 |

先打印校准页确认物理尺寸和偏移，再打印真实标签。软件预览或 ZPL 测试通过不等于真实走纸正确，仍需在目标打印机和标签纸上验证。

## 开机自启

可使用 Windows 任务计划程序，登录后运行：

```bat
python label_client.py --server http://<SERVER_ADDRESS> --once
```

按实际部署方式配置为循环运行或使用 `--gui` 的常驻模式。不要在任务中保存明文 Token 或口令到公开文件。

## 测试

```bash
python -m unittest test_label_client.py
```

## 许可与第三方组件

主要使用 Pillow、qrcode、pywin32（仅在 Windows 运行打印功能时需要）。分发打包产物前请遵守各依赖的许可证，并核对本目录中的通用 Logo 素材是否适合你的组织使用。
