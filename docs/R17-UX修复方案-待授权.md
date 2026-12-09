# R17 UX 类缺陷修复方案（待授权）

> 生成时间：2026-12-09
> 依据：`docs/R17-全角色全功能测试记录-20261208.md` 的 P2/P3 UX 类条目
> 遵循：`UI_CHANGE_PROTOCOL.md`「先方案、后动手」
> 状态：**方案已提交，等待用户逐项授权。尚未改动任何 CSS/模板/JS。**

---

## 0. 总体说明

本轮 UX 类共 **20 条**，按影响面与风险分成 4 组：

| 组 | 主题 | 条目数 | 风险 | 建议 |
|---|---|---|---|---|
| **A** | 可读性基线（对比度 / 字号 / 点击目标）| 3 | **低**（只改 CSS 数值，不改结构）| 优先做 |
| **B** | 表单与交互可用性（label / 提示 / 员工入口 / 扫码）| 5 | 中（改模板结构）| 第二批 |
| **C** | 性能与状态一致性（负载 / 状态标签 / 术语 / 日期）| 5 | 中 | 第三批 |
| **D** | 无障碍与细节（aria / details / PWA / 404 溢出）| 7 | 低-中 | 随批次做 |

---

## A 组：可读性基线（3 条）

### A1 / R17-P2-02 对比度不达 WCAG AA

**问题量化（实测）**

| 颜色变量 | 当前值 | 白底对比度 | 画布底对比度 | WCAG AA (4.5:1) |
|---|---|---|---|---|
| `--muted` | `#6e8086` | **4.12:1** | **3.68:1** | ❌ 不达标 |
| `--ink` | `#1c2d34` | 14.24:1 | 12.72:1 | ✅ |
| `--teal` | `#18736e` | 5.65:1 | 5.05:1 | ✅ |

**影响范围**：约 3 万处（所有用 `--muted` 的次要文字：说明、时间、备注、辅助信息）

**修改前 → 修改后**

```diff
  :root {
-   --muted: #6e8086;   /* 白底 4.12:1 ❌ */
+   --muted: #556669;   /* 白底 6.02:1 ✅ 画布 5.37:1 ✅ */
  }
```

**候选色对比（供选择）**

| 候选 | 白底 | 画布底 | 视觉观感 |
|---|---|---|---|
| `#5a6b70` | 5.57:1 | 4.97:1 | 最接近原色，改动最轻 |
| **`#556669`** | **6.02:1** | **5.37:1** | **推荐：达标且不过分深** |
| `#4f6064` | 6.58:1 | 5.88:1 | 偏深，次要信息会和主文抢注意力 |

**视觉示意（文字深浅变化）**

```
修改前  #6e8086  次要说明文字 ────  偏浅，灰底上发虚
修改后  #556669  次要说明文字 ────  清晰可读，仍明显弱于主文 #1c2d34
```

**改动清单**

| 文件 | 改动 |
|---|---|
| `css/00-base.css` | `--muted` 值替换（1 行）|
| 其它 4 个 CSS 模块 | **不改**（都用变量引用）|
| 模板 | **不改** |

**风险**：极低。所有使用 `--muted` 的地方统一变深一点，不影响布局。
**验证**：脚本重算对比度 + Chrome 截图目视对比。

---

### A2 / R17-P2-03 字号 <11px

**问题量化（实测）**

| 文件 | <11px 处数 | 明细 |
|---|---|---|
| `00-base.css` | **59** | 10px × 45、9px × 14 |
| `20-pages.css` | **40** | 10px × 23、10.5px × 10、9px × 4、9.5px × 3 |
| `99-late-fixes.css` | 5 | 10px × 3、10.5px × 2 |
| `10-components.css` | 1 | 10px × 1 |
| **合计** | **105 处** | |

**影响范围**：报告估 1.6 万处元素（每处规则作用于多个元素）

**修改前 → 修改后**

```diff
  /* 表头 */
- .data-table thead th { font-size: 10px; }
+ .data-table thead th { font-size: 11px; }

  /* 状态标签 */
- .tag { font-size: 9px; padding: 1px 6px; }
+ .tag { font-size: 11px; padding: 2px 7px; }

  /* 设备状态按钮、筛选 label、用户角色 */
- ... { font-size: 10px; }
+ ... { font-size: 11px; }
```

**统一规则**：所有 `<11px` 的字号一律提到 **11px**（9px/9.5px/10px/10.5px → 11px）

**视觉示意**

```
修改前  表头「资产编码」10px      ──  小到需要凑近看
修改后  表头「资产编码」11px      ──  仍紧凑，但可正常阅读
```

**为什么是 11px 而不是 12px**

- 后台系统信息密度高，全站提到 12px 会让表格行高增加约 8%，单屏可见行数减少
- 11px 是「可读性 vs 密度」的平衡点
- 若你希望更宽松，可全站 12px（行高会增加，需要重新调分页每页条数）

**风险**：低-中。字号变大可能撑破部分紧凑布局（表格行高、标签宽度）。
**验证**：22 页 × 3 视口截图对比 + 检查是否出现换行/溢出。

---

### A3 / R17-P2-04 点击目标偏小

**问题量化（报告实测）**

| 元素 | 当前尺寸 | 移动端标准 |
|---|---|---|
| 分页按钮 | 22×19px | ❌ 需 ≥44×44 |
| 表格行内「审批」 | 24×16px | ❌ |
| 「查看明细」 | 12×64px | ❌（高度不足）|
| 首页状态行 | 高 16px | ❌ |

**修改前 → 修改后**

```diff
  /* 分页按钮 */
- .pagination a, .pagination span { padding: 2px 6px; font-size: 10px; }
+ .pagination a, .pagination span {
+   padding: 6px 10px;      /* 高度 19 → 28 */
+   font-size: 11px;
+   min-width: 28px;
+   display: inline-flex; align-items: center; justify-content: center;
+ }

  /* 表格行内操作按钮 */
- .table-action { padding: 0; font-size: 10px; }
+ .table-action {
+   padding: 4px 8px;       /* 高度 16 → 24 */
+   font-size: 11px;
+   min-height: 24px;
+ }

  /* 移动端统一放大到 44px */
+ @media (max-width: 760px) {
+   .pagination a, .pagination span,
+   .table-action, .button, .module-tab {
+     min-height: 44px;
+     min-width: 44px;
+   }
+ }
```

**关于 44px 标准的实际取舍**

报告按 WCAG 2.5.5 / Apple HIG 的 **44×44** 提要求。但：

| 场景 | 44px 是否有必要 |
|---|---|
| **桌面端**（鼠标）| ⚠️ 不必。WCAG 2.5.8 对指针设备只要求 **24×24** |
| **移动端**（触摸）| ✅ 必要 |

**我的建议**：
- **桌面端**：分页/按钮提到 **24×24 最小**（符合 WCAG 2.5.8 AA）
- **移动端**：提到 **44×44**（符合触摸标准）

**视觉示意**

```
修改前   [<] [1] [2] [3] [>]     每个 22×19，密集但难点
修改后   [ < ] [ 1 ] [ 2 ] [ 3 ] [ > ]   每个 28×28，好点
移动端   [  <  ] [  1  ] [  2  ] [  >  ]  每个 44×44
```

**风险**：中。分页按钮变大后每行可显示页码减少（需要调整每页显示数量）。
**验证**：Chrome 实测每个元素的 `getBoundingClientRect()` + 真实点击测试。

---

## B 组：表单与交互可用性（5 条）

### B1 / R17-P2-05 表单 label 未关联控件

**问题**：点 label 不聚焦输入框（`activeElement` 为 BODY）

**受影响页面（报告实测）**：账号权限管理建号、Excel 导入、库存占用「处理」、离线拒绝原因、审批备注

**修改前 → 修改后**

```html
<!-- 修改前：label 和 input 无关联 -->
<label>复核说明</label>
<textarea name="review_note"></textarea>

<!-- 修改后：for + id 关联 -->
<label for="review-note">复核说明</label>
<textarea id="review-note" name="review_note"></textarea>
```

**为什么登录页能聚焦**：登录页用的是「包裹式」写法
```html
<label>用户名 <input name="username"></label>
```

**方案**：两种写法都合规，统一改为 `for` + `id`（更灵活，支持复杂布局）

**风险**：低。纯 HTML 属性补充，不改结构。
**验证**：Chrome 实测 `label.click()` → 检查 `activeElement`。

---

### B2 / R17-P2-09 员工检索结果无可点链接

**问题**：员工在检索页能看到资产卡片，但**所有链接都被 `{% if user_is_operator %}` 包住**，无处可去。

**修改前 → 修改后**

```diff
  {% for item in results %}
  <article class="result-card">
    <strong>{{ item.name }}</strong>
    <span class="code">{{ item.asset_code }}</span>
    <span class="tag">{{ item.get_status_display }}</span>
-   {% if user_is_operator %}
-     <a href="{% url 'asset_lifecycle' item.id %}">查看履历</a>
-     <a href="{% url 'warehouse_asset_edit' item.id %}">编辑</a>
-   {% endif %}
+   {# 员工也要能看自己的东西：详情/履历对所有登录用户开放 #}
+   <a href="{% url 'asset_lifecycle' item.id %}">查看履历</a>
+   {% if user_is_operator %}
+     <a href="{% url 'warehouse_asset_edit' item.id %}">编辑</a>
+   {% endif %}
  </article>
  {% endfor %}
```

**关键点**：`asset_lifecycle`（资产履历）本身是只读页，员工看自己借的设备是合理的；`编辑` 仍然只给运营角色。

**需要确认**：员工能否看**别人**的资产履历？
- 方案 A：所有资产履历对登录用户开放（当前 `asset_lifecycle` 视图的权限就是这样）
- 方案 B：员工只能看 `current_holder=自己` 的资产

**我建议 A**（保持现状权限，只解开前端隐藏），因为库存信息对内网本来就该透明。

**风险**：低。
**验证**：员工账号实测点链接能打开履历页。

---

### B3 / R17-P2-06 首屏常驻提示不可关闭

**问题**：全站顶部 1-2 条提示（账号资料待补全 76px + 借用台账盲区 38px），**不可关闭**，挤压首屏。

**修改前 → 修改后**

```diff
  {% if global_incomplete_profile_count %}
- <div class="notice warning" role="status">
+ <div class="notice warning dismissible" role="status" data-dismiss-key="profile-incomplete">
    <strong>账号资料待补全</strong> 有 {{ ... }} 个启用账号缺少中文名
    <a href="...">去设置</a>
+   <button class="notice-close" aria-label="关闭提示" data-dismiss>&times;</button>
  </div>
  {% endif %}
```

配套 JS（加到 `web_base.html` 已有的脚本块）：
```javascript
// 可关闭提示：记住用户选择，7 天内不再显示
document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-dismiss]');
  if (!btn) return;
  const notice = btn.closest('[data-dismiss-key]');
  if (!notice) return;
  const key = 'dismissed-notice-' + notice.dataset.dismissKey;
  try { localStorage.setItem(key, Date.now()); } catch (err) {}
  notice.remove();
});
// 页面加载时隐藏已关闭的提示
document.querySelectorAll('[data-dismiss-key]').forEach((notice) => {
  const key = 'dismissed-notice-' + notice.dataset.dismissKey;
  try {
    const ts = localStorage.getItem(key);
    if (ts && Date.now() - Number(ts) < 7 * 864e5) notice.remove();
  } catch (err) {}
});
```

**视觉示意**

```
修改前
┌────────────────────────────────────────────┐
│ ⚠ 账号资料待补全  有 2 个账号缺少中文名 去设置 │  76px
├────────────────────────────────────────────┤
│ ⚠ 借用台账盲区  261 件资产无持有人 去补录    │  38px
├────────────────────────────────────────────┤
│ 页面标题                                    │  ← 首屏被挤压 114px
└────────────────────────────────────────────┘

修改后
┌────────────────────────────────────────────┐
│ ⚠ 账号资料待补全  有 2 个账号缺少中文名 去设置 ✕│  76px（可关）
└────────────────────────────────────────────┘
（关掉后首屏直接看到页面标题）
```

**风险**：低。纯前端增强，不影响后端。
**注意**：提示「不可关闭」可能是有意设计（强制提醒补数据）。如果你希望**始终强制显示**，那这条就不改。

**需要你确认**：这类提示是「必须看到」还是「可以关掉」？

---

### B4 / R17-P2-10 综合检索页失焦后 HID 扫码无响应

**问题**：`/assets/lookup/` 页不在全局扫码白名单，只依赖输入框 `autofocus`；用户点空白处后扫码枪输入丢失。

**修改前 → 修改后**

```javascript
// web_base.html 里已有全局扫码处理，检查白名单页面
const SCAN_PAGES = [
  '/warehouse/', '/warehouse/search/', '/requests/new/',
  // ...
];

// 修改：把 /assets/lookup/ 加入白名单
+ '/assets/lookup/',
```

**风险**：低。
**验证**：真实扫码枪或模拟 HID 输入测试（失焦状态下输入 + Enter）。

---

### B5 / R17-P2-20 移动端全局搜索隐藏

**问题**：`.quick-search` 在移动端宽高为 0，业务页内无法发起全局检索。

**修改前 → 修改后**

```diff
  @media (max-width: 760px) {
-   .quick-search { display: none; }
+   /* 移动端改为底部导航里的「搜索」入口 */
+   .quick-search { display: none; }
+   .mobile-nav-link[data-search] { display: flex; }
  }
```

或者更简单的方案：移动端顶部保留一个搜索图标，点击展开全屏搜索。

**视觉示意**

```
修改前（移动端）
┌──────────────┐
│ 售后仓库      │  ← 没有搜索入口，只能从工作台进
│ 工作台       │
└──────────────┘

修改后（移动端）
┌──────────────┐
│ 售后仓库   🔍│  ← 顶部搜索图标，点击展开
│ 工作台       │
└──────────────┘
```

**风险**：中。涉及移动端布局调整。
**验证**：Chrome 移动视口（390×844）实测。

---

## C 组：性能与一致性（5 条）

### C1 / R17-P2-08 检索页负载过重

**问题**：`/assets/lookup/?q=` HTML 443KB、DOM 7148 节点、DCL 538ms，一次性渲染 138~500 条全字段。

**修改前 → 修改后**

```diff
  # legacy.py asset_lookup 视图
- for asset in assets:  # 最多 500 条全字段
+ for asset in assets[:50]:  # 限制首屏 50 条
      cards.append({...})
+ context['has_more'] = len(assets) > 50
```

模板加提示：
```html
{% if has_more %}
<div class="notice">显示前 50 条结果。请补充关键词缩小范围。</div>
{% endif %}
```

**性能预估**

| 指标 | 修改前 | 修改后（50 条）|
|---|---|---|
| HTML 大小 | 443KB | ~44KB |
| DOM 节点 | 7148 | ~750 |
| DCL | 538ms | ~80ms |

**风险**：低-中。可能影响「想一次看全部」的使用习惯，但加提示可缓解。

**需要注意**：如果有用户依赖「一次看到所有结果」，需要先确认。

---

### C2 / R17-P2-11 审批队列状态标签不一致

**问题**：`ApprovalTask.approved` 映射成「已通过」，但单据实际是「待仓库处理」；队列 238 条只有三种标签，无「已完成」。

**修改前 → 修改后**

```diff
  <!-- approval_queue.html -->
- <span class="tag">{{ task.get_status_display }}</span>
+ <span class="tag">{{ task.request.get_status_display }}</span>
```

或者显示两层：
```html
<span class="tag {{ task.request.status }}">{{ task.request.get_status_display }}</span>
<span class="tag-sub">{{ task.get_status_display }}</span>
```

**视觉示意**

```
修改前  [已通过]        ← 有歧义：是审批通过了，还是单据完成了？
修改后  [待仓库处理]     ← 显示单据真实状态
        审批已通过       ← 小字补充审批状态
```

---

### C3 / R17-P3-09 术语混用

**问题**：资产 212 / 物品 102 / 设备 53 / 耗材 54 / 成品 37 / 配件 33（模板全文计数）

**建议统一口径**

| 场景 | 统一用词 |
|---|---|
| 单件实物（有 SN/编码）| **资产** |
| 按数量管理 | **耗材配件** |
| 两者统称 | **物品** |
| 组装体 | **成品设备** |

**改动量**：约 30 处模板文案。

**风险**：低，但需要逐处判断上下文（不能全局替换）。

---

### C4 / R17-P3-04 日期展示口径混用

**问题**：`YYYY-MM-DD` 与 `MM-DD HH:mm` 同屏。

**统一方案**

| 场景 | 格式 |
|---|---|
| 表格列表（空间紧）| `MM-DD HH:mm` |
| 详情页/表单 | `YYYY-MM-DD` |
| 导出 CSV | `YYYY-MM-DD` |

---

### C5 / R17-P3-01 title 与 h1 不一致

**问题**：10 类页面 title 和 h1 文案不同（如 `/` → title「工作台」/ h1「仓库工作台」）。

**修改**：统一让 `<title>` 使用「h1 文案 + 系统名」。

---

## D 组：无障碍与细节（7 条）

| 编号 | 问题 | 改动 | 风险 |
|---|---|---|---|
| **P2-01** | htmx 空载 + 每页 1 条 CSP 违规 | 移除 htmx 引用（省 50KB + 消除违规）| 低（需确认无 `hx-*` 依赖）|
| **P3-02** | 用户菜单 `details` Esc 不关闭、缺 aria | 加 `aria-expanded` + Esc 关闭 JS | 低 |
| **P3-03** | 消息提示无 `role=alert` | 给 `.notice` 加 `role="alert"` / `aria-live` | 低 |
| **P3-05** | 只读角色统一显示「仓库人员」| 按实际角色显示标签 | 低 |
| **P3-06** | 非管理员 `is_staff=1` 可进 /admin/ | 限制为 superuser | 低 |
| **P3-07** | PWA 安装入口不可见 | 调整 CSS 或加自定义安装提示 | 中 |
| **P3-14** | 移动端 404 页水平溢出 | 修 CSS（已新增 404 页，顺手修）| 低 |

---

## 执行计划（建议顺序）

| 批次 | 内容 | 预计改动文件 | 验证方式 |
|---|---|---|---|
| **第 1 批** | A1 对比度 + A2 字号 | 5 个 CSS | 对比度脚本 + 22 页截图 |
| **第 2 批** | A3 点击目标 | 5 个 CSS | getBoundingClientRect 实测 |
| **第 3 批** | B1 label + D 组（aria/细节）| 模板 + JS | Chrome 交互测试 |
| **第 4 批** | B2 员工链接 + C2 状态标签 + C5 title | 模板 | 角色实测 |
| **第 5 批** | B3 可关闭提示 + B5 移动端搜索 | 模板 + JS + CSS | 移动端实测 |
| **第 6 批** | C1 检索页限流 + C3 术语 + C4 日期 | 视图 + 模板 | 性能实测 |
| **第 7 批** | B4 扫码白名单 + P2-01 移除 htmx | JS + 模板 | 扫码实测 |

---

## 需要你确认的 6 个决策点

| # | 问题 | 我的建议 |
|---|---|---|
| **1** | A1 对比度用哪个色？`#5a6b70`(5.57) / `#556669`(6.02) / `#4f6064`(6.58) | **`#556669`** |
| **2** | A2 字号统一到 **11px** 还是 **12px**？ | **11px**（保密度）|
| **3** | A3 点击目标：桌面 24px / 移动 44px 分级，还是全部 44px？ | **分级** |
| **4** | B2 员工能否看**别人**的资产履历？ | **能**（内网透明）|
| **5** | B3 首屏提示是「必须看到」还是「可以关掉」？ | **可关**（7 天不再提示）|
| **6** | C1 检索结果限制 50 条，可接受吗？ | 可接受 |

**回复「按建议执行」或逐项指定，我再开始改。**

**注意**：本轮 UX 改动涉及全站视觉，按协议必须你授权。上面所有「修改前 → 修改后」都是**方案示意，代码尚未改动**。
