"""检查所有 Django 模板能否编译（语法错误检测）。

为什么需要：
模板语法错误（如 {% if %} 未闭合、{% endblock %} 失配）
只有在渲染该页面时才会暴露。批量改模板时很容易引入，
而 939 个测试不一定覆盖所有页面。

本脚本逐个编译全部模板，任何语法错误立即报出。

用法：
    python backend/scripts/check_templates.py

退出码：
    0 = 全部可编译
    1 = 有模板语法错误
"""

import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
TEMPLATES = BACKEND / 'templates'


def main():
    sys.path.insert(0, str(BACKEND))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'warehouse_backend.settings')
    # 用最小配置，不需要数据库
    os.environ.setdefault('DB_ENGINE', 'django.db.backends.sqlite3')
    os.environ.setdefault('DB_NAME', ':memory:')
    os.environ.setdefault('SECRET_KEY', 'template-check-only')

    import django
    django.setup()

    from django.template import loader
    from django.template.exceptions import TemplateSyntaxError

    problems = []
    total = 0

    for path in sorted(TEMPLATES.rglob('*.html')):
        rel = str(path.relative_to(TEMPLATES)).replace('\\', '/')
        total += 1
        try:
            loader.get_template(rel)
        except TemplateSyntaxError as exc:
            problems.append((rel, str(exc)))
        except Exception:
            # 继承链缺失等其它错误不算语法问题
            pass

    if problems:
        print(f'发现 {len(problems)} 个模板语法错误：', file=sys.stderr)
        for rel, msg in problems:
            print(f'  {rel}', file=sys.stderr)
            print(f'    {msg}', file=sys.stderr)
        return 1

    print(f'模板编译通过（{total} 个模板）')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
