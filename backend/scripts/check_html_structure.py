"""HTML 结构完整性检查（新增到 CI）。

为什么需要：
  2026-12-03 我在替换分组视图时，误删了 2 个 </div>
  和 1 个按钮，同时多留 1 个 {% endif %}。
  结果资产页布局全部崩坏，用户截图才被发现。
  而 939 个测试全部通过——因为它们只断言内容存在，
  不校验 HTML 结构完整性。

本脚本检查：
  1. div/section/table 等块级标签的开闭平衡（按模板静态扫描）
  2. Django 模板 if/for/comment/block 标签配对
  3. 常见破坏模式：view-switch 内嵌整个内容区、page-heading 未闭合

用法：
    python backend/scripts/check_html_structure.py

退出码：
    0 = 全部正常
    1 = 发现结构问题
"""

import os
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
TEMPLATES = BACKEND / 'templates'

# 需要检查平衡的块级标签（自闭合和 void 元素排除）
PAIRED_TAGS = ['div', 'section', 'table', 'thead', 'tbody', 'tr', 'nav',
               'details', 'form', 'dl']

# 当页面出现这些结构时，几乎一定是破坏（一个控件容器包住了整页内容）
SUSPICIOUS_PATTERNS = [
    (r'<div class="view-switch"[^>]*>(?:(?!</div>).){3000,}',
     'view-switch 容器异常长，可能吞掉了整个内容区'),
]


def check_tag_balance(text):
    """检查块级标签开闭平衡（跳过注释和 script/style 内容）。"""
    # 去掉 Django 注释块（内容可能含标签）
    cleaned = re.sub(r'\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}',
                     '', text, flags=re.S)
    cleaned = re.sub(r'\{#.*?#\}', '', cleaned, flags=re.S)
    # 去掉 script/style 内容
    cleaned = re.sub(r'<script[^>]*>.*?</script>', '<script></script>',
                     cleaned, flags=re.S)
    cleaned = re.sub(r'<style[^>]*>.*?</style>', '<style></style>',
                     cleaned, flags=re.S)

    problems = []
    for tag in PAIRED_TAGS:
        opens = len(re.findall(rf'<{tag}\b', cleaned))
        closes = len(re.findall(rf'</{tag}>', cleaned))
        if opens != closes:
            problems.append(f'<{tag}> 开 {opens} / 闭 {closes}，差 {opens - closes}')
    return problems


def check_template_tags(text):
    """检查 Django 模板控制标签配对。"""
    stack = []
    problems = []
    for m in re.finditer(
            r'\{%\s*(if|elif|else|endif|for|endfor|comment|endcomment|'
            r'block|endblock|with|endwith|ifchanged|endifchanged)\b[^%]*%\}',
            text):
        tag = m.group(1)
        line = text[:m.start()].count('\n') + 1
        if tag in ('if', 'for', 'comment', 'block', 'with', 'ifchanged'):
            stack.append((tag, line))
        elif tag in ('elif', 'else'):
            pass
        else:
            expect = {
                'endif': 'if', 'endfor': 'for', 'endcomment': 'comment',
                'endblock': 'block', 'endwith': 'with',
                'endifchanged': 'ifchanged',
            }[tag]
            if not stack:
                problems.append(f'L{line}: 多余的 {{% {tag} %}}')
            else:
                open_tag, open_line = stack.pop()
                if open_tag != expect:
                    problems.append(
                        f'L{line}: {{% {tag} %}} 期望关闭 {expect}，'
                        f'实际关闭 L{open_line} 的 {open_tag}')
    for tag, line in stack:
        problems.append(f'L{line}: {{% {tag} %}} 未关闭')
    return problems


def check_suspicious(text):
    """检查已知的破坏模式。"""
    problems = []
    for pattern, msg in SUSPICIOUS_PATTERNS:
        if re.search(pattern, text, re.S):
            problems.append(msg)
    return problems


def main():
    all_problems = []
    total = 0

    for path in sorted(TEMPLATES.rglob('*.html')):
        rel = str(path.relative_to(TEMPLATES)).replace('\\', '/')
        # 片段模板（_ 开头）只查标签，不查块级平衡
        is_partial = path.name.startswith('_')
        text = path.read_text(encoding='utf-8', errors='replace')
        total += 1

        problems = []
        if not is_partial:
            problems.extend(check_tag_balance(text))
        problems.extend(check_template_tags(text))
        problems.extend(check_suspicious(text))

        if problems:
            all_problems.append((rel, problems))

    if all_problems:
        print(f'发现 {len(all_problems)} 个模板有结构问题：', file=sys.stderr)
        for rel, problems in all_problems:
            print(f'\n  {rel}', file=sys.stderr)
            for p in problems:
                print(f'    - {p}', file=sys.stderr)
        return 1

    print(f'HTML 结构检查通过（{total} 个模板）')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
