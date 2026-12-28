"""检查模板里是否存在跨行 {# #} 注释（Django 只支持单行）。

为什么需要这个检查：
Django 的 {# ... #} 语法只对单行有效。写跨行会被原样输出到 HTML，
用户能在页面上看到注释文字。这个问题我在 2026-12-01 的三次改造中
反复出现，靠人工记不住，必须自动化拦截。

用法：
    python scripts/check_multiline_comments.py

退出码：
    0 = 无问题
    1 = 发现跨行注释
"""

import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
TEMPLATES = BACKEND / 'templates'


def main():
    problems = []
    for path in sorted(TEMPLATES.rglob('*.html')):
        text = path.read_text(encoding='utf-8', errors='replace')
        for match in re.finditer(r'\{#((?:[^#]|#(?!\}))*?)\#\}', text, re.S):
            body = match.group(1)
            if '\n' in body:
                line = text[:match.start()].count('\n') + 1
                problems.append(
                    (str(path.relative_to(TEMPLATES)), line,
                     body.strip().splitlines()[0][:60]))

    if problems:
        print('发现跨行 {# #} 注释（Django 只支持单行，会被输出到页面）：',
              file=sys.stderr)
        for name, line, snippet in problems:
            print(f'  {name}:{line}  {snippet}', file=sys.stderr)
        print()
        print('请改为 {% comment %} ... {% endcomment %}', file=sys.stderr)
        return 1

    total = len(list(TEMPLATES.rglob('*.html')))
    print(f'模板注释格式正确（{total} 个模板，无跨行 {{# #}}）')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
