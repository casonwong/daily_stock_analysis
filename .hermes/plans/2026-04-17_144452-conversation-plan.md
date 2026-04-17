# 持仓新闻监控 + 飞书推送

## Goal

新增后台任务：定时轮询持仓股票的新闻，LLM 判断重大性，命中有重大影响的新闻时自动触发分析并推送飞书。

## Current Context

- 飞书 Webhook 已配置（`FEISHU_WEBHOOK_URL` 在 `.env` 中）
- 搜索服务 `SearchService.search_stock_news()` 可用，支持多搜索引擎
- 分析流水线 `pipeline.analyze_stock()` 完整可用
- 调度器 `Scheduler.add_background_task()` 支持后台任务注册
- `PortfolioService.get_portfolio_snapshot()` 可获取持仓股票列表
- 现有 `EventMonitor` 只支持价格/成交量，无新闻能力
- `news_intel` 表有 URL 去重机制，可复用

## Proposed Approach

在 `src/agent/events.py` 扩展 EventMonitor，新增 `NEWS_MONITOR` 类型规则；在 `main.py` schedule 模式中注册一个独立后台任务（不走 EventMonitor 框架，因为 EventMonitor 设计为轻量规则匹配，不适合 LLM 判断逻辑）。

### 架构决策

**不复用 EventMonitor**，原因：
- EventMonitor 是轻量阈值匹配（价格/量），不适合 LLM 判断
- EventMonitor 规则是一次性的（触发后变 TRIGGERED），新闻监控需要持续运行
- 新闻监控需要去重逻辑（URL hash），EventMonitor 没有

**新建独立模块 `src/news_monitor.py`**，职责清晰：
1. 从 PortfolioService 拉持仓股票
2. 对每只股票搜近 1 小时新闻
3. 调 LLM 做轻量判断（只判断"是否重大"，不做完整分析）
4. 命中 → 调 `pipeline.analyze_stock()` 完整分析 → 推飞书
5. 用 URL/标题 hash 去重，避免重复推送

## Step-by-Step Plan

### Step 1: 新建 `src/news_monitor.py`

核心类 `NewsMonitor`：

```python
class NewsMonitor:
    def __init__(self, config, search_service, portfolio_service, pipeline, notifier):
        self._seen_hashes: set = set()  # 内存去重（重启后重置）
        self._db_seen_hashes: set = set()  # 从 news_intel 表加载的历史 hash

    def get_portfolio_stock_codes(self) -> List[str]:
        """从 PortfolioService 拉所有活跃持仓的 symbol"""

    def fetch_recent_news(self, code: str, stock_name: str) -> List[SearchResult]:
        """调 SearchService.search_stock_news()，限制 max_results=5"""

    def judge_significance(self, news_items: List[SearchResult], stock_name: str) -> Optional[Dict]:
        """轻量 LLM 调用：输入新闻列表，输出是否重大 + 利好/利空"""

    def _compute_hash(self, url: str, title: str) -> str:
        """URL + 标题 SHA256 前 16 位，用于去重"""

    def run_once(self) -> List[Dict]:
        """一轮完整检查：拉持仓 → 搜新闻 → LLM 判断 → 去重 → 返回待推送列表"""

    def analyze_and_notify(self, code: str, news_context: str) -> bool:
        """调 pipeline.analyze_stock() 完整分析，然后推飞书"""
```

### Step 2: LLM 重大性判断 Prompt

轻量调用，不走完整分析流水线：

```
你是财经新闻重大性判断助手。给定以下{股票名称}的最新新闻，请判断是否有"重大"事件。

重大事件定义：
- 重大利好/利空：业绩大幅超预期/不及预期、重大并购重组、政策重大变化、高管变动、重大诉讼/处罚、行业重大事件
- 非重大：日常经营动态、常规研报评级调整、小幅人事变动、无实质内容的转载

新闻内容：
{news_items_text}

请以 JSON 回复：
{"significant": true/false, "direction": "positive/negative/neutral", "summary": "一句话总结"}
```

使用 `agent_model_service` 获取可用模型，单次调用 token 消耗很小（<500）。

### Step 3: 接入调度器

修改 `main.py`（约 905 行附近），在 `background_tasks` 中注册：

```python
# 新增配置项：NEWS_MONITOR_ENABLED, NEWS_MONITOR_INTERVAL_MINUTES, NEWS_MONITOR_TRADING_WINDOWS
if getattr(config, 'news_monitor_enabled', False):
    from src.news_monitor import NewsMonitor
    monitor = NewsMonitor(config=config)
    background_tasks.append({
        "task": monitor.run_once,
        "interval_seconds": max(300, config.news_monitor_interval_minutes * 60),  # 最低5min
        "run_immediately": False,
        "name": "news_monitor",
    })
```

### Step 4: 新增配置项

在 `src/config.py` 和 `src/core/config_registry.py` 中添加：

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `NEWS_MONITOR_ENABLED` | bool | false | 是否启用新闻监控 |
| `NEWS_MONITOR_INTERVAL_MINUTES` | int | 5 | 轮询间隔（分钟） |
| `NEWS_MONITOR_TRADING_WINDOWS` | str | "08:15-16:30" | 运行时段（HH:MM-HH:MM,逗号分隔支持多段） |

更新 `.env.example` 添加示例。

### Step 5: 飞书推送格式

使用现有 `NotificationService.send()`，内容格式：

```
🚨 持仓快讯 | {股票名称} ({代码})
{利好/利空} | {LLM 一句话总结}

📰 相关新闻：
1. {标题} ({来源})
2. ...

📊 正在生成详细分析报告...
```

分析完成后追加完整报告（复用现有通知分页机制）。

### Step 6: 去重机制

两层去重：
1. **内存去重**：`self._seen_hashes: set` — 本轮运行内不重复
2. **数据库去重**：启动时从 `news_intel` 表加载近 24h 的 URL hash，跨重启不重复

hash 算法：`sha256(url or title)[:16]`

## Files Likely to Change

| 文件 | 改动类型 | 说明 | 状态 |
|---|---|---|---|
| `src/news_monitor.py` | **新建** | 核心监控逻辑 | ✅ 已完成 |
| `main.py` | 修改 | 注册后台任务（~905 行） | ✅ 已完成 |
| `src/config.py` | 修改 | 新增 3 个配置字段 | ✅ 已完成 |
| `src/core/config_registry.py` | 修改 | 新增 3 个配置注册项 | ✅ 已完成 |
| `.env.example` | 修改 | 添加配置示例 | ✅ 已完成 |
| `tests/test_news_monitor.py` | **新建** | 单元测试 | ❌ 待完成 |

## Tests / Validation

1. **单元测试**：`tests/test_news_monitor.py`
   - `test_get_portfolio_stock_codes` — mock PortfolioService 返回持仓
   - `test_judge_significance_positive` — mock LLM 返回重大利好
   - `test_judge_significance_negative` — mock LLM 返回重大利空
   - `test_judge_significance_not_significant` — mock LLM 返回非重大
   - `test_dedup_by_hash` — 相同 URL 不重复触发
   - `test_analyze_and_notify` — mock pipeline + notifier

2. **集成验证**：
   - `python main.py --schedule` 启动，观察日志是否注册 news_monitor 任务
   - 手动配置一只持仓股票，等待一轮轮询
   - 确认飞书收到推送

3. **CI Gate**：`./scripts/ci_gate.sh`

## Risks / Tradeoffs

- **LLM 调用频率**：每只持仓股每轮 1 次判断调用。假设 10 只持仓、15 分钟间隔 → 每小时 40 次轻量调用。需确认 LLM 额度够用。
- **搜索 API 限流**：同样频率对搜索 API 的压力。建议间隔不低于 15 分钟。
- **非交易时段**：开盘前/收盘后新闻可能延迟。可选优化：仅交易时段轮询。
- **内存去重重启丢失**：设计为从 DB 补偿，但首次启动后 24h 内的旧新闻可能重复推送一次（可接受）。

## 用户确认的需求

- 轮询间隔：5 分钟
- 运行时段：08:15 ~ 16:30（连续不断，覆盖午休，防止错过盘中大新闻）
- 推送阈值：仅极端事件（保守策略）
- LLM：先预留接口，`judge_significance()` 内先放 stub（返回 `{"significant": False}` 或按简单关键词过滤），后续用户提供模型后再接入
- 独立新建 `.py`

### 运行时段判断逻辑

```python
# 默认 08:15 ~ 16:30 一段连续，也支持多段配置
_TRADING_WINDOWS = [
    (time(8, 15), time(16, 30)),
]
```

非交易时段 `run_once()` 直接 return，不执行任何操作。

### Stub LLM 判断（Phase 1）

```python
def judge_significance(self, news_items, stock_name) -> Optional[Dict]:
    """Phase 1: 关键词过滤 stub，Phase 2 接入 LLM"""
    EXTREME_KEYWORDS = [
        "暴雷", "爆雷", "退市", "ST", "重大违规", "立案调查",
        "重组", "借壳", "重大资产", "业绩暴增", "业绩暴跌",
        "净利润.*下降.*50", "净利润.*增长.*50",
        "实控人", "董事长.*被", "高管.*刑拘",
        "重大合同", "中标.*亿", "重大突破",
    ]
    for item in news_items:
        text = f"{item.title} {item.snippet}"
        for kw in EXTREME_KEYWORDS:
            if re.search(kw, text):
                return {"significant": True, "direction": "unknown", "summary": item.title}
    return None
```
