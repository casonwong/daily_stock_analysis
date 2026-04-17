# -*- coding: utf-8 -*-
"""
===================================
持仓新闻监控模块
===================================

职责：
1. 定时轮询持仓股票的新闻
2. 用关键词过滤判断是否为极端事件
3. 命中时触发完整分析并推送飞书

设计：
- 独立后台任务，通过 Scheduler.add_background_task() 注册
- 仅在配置的运行时段内执行（默认 08:15-16:30）
- Phase 1: 关键词过滤 stub；Phase 2: 接入 LLM 判断
"""

import hashlib
import logging
import re
from datetime import datetime, time
from typing import Any, Dict, List, Optional, Tuple

from src.config import get_config, Config
from src.notification import NotificationService, NotificationBuilder
from src.search_service import SearchService, SearchResult

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 事件关键词（Phase 1 stub）- 支持 strict/loose 两档，带情感标注
# sentiment: "bullish" 利好, "bearish" 利空, "neutral" 中性
# ---------------------------------------------------------------------------
_KEYWORD_RULES = [
    # --- 利空 ---
    (r"暴雷",           "bearish", True),
    (r"爆雷",           "bearish", True),
    (r"退市",           "bearish", True),
    (r"强制退市",       "bearish", True),
    (r"\bST\b",         "bearish", True),
    (r"重大违规",       "bearish", True),
    (r"立案调查",       "bearish", True),
    (r"立案侦查",       "bearish", True),
    (r"财务造假",       "bearish", True),
    (r"欺诈发行",       "bearish", True),
    (r"业绩暴跌",       "bearish", True),
    (r"净利润.*下降.*(5|6|7|8|9)0", "bearish", True),
    (r"实控人.*被",     "bearish", True),
    (r"董事长.*被",     "bearish", True),
    (r"高管.*刑拘",     "bearish", True),
    (r"高管.*逮捕",     "bearish", True),
    (r"营收.*下降",     "bearish", False),
    (r"减持",           "bearish", False),
    (r"解禁",           "bearish", False),

    # --- 利好 ---
    (r"业绩暴增",       "bullish", True),
    (r"净利润.*增长.*(5|6|7|8|9)0", "bullish", True),
    (r"重大合同",       "bullish", True),
    (r"中标.*亿",       "bullish", True),
    (r"重大突破",       "bullish", True),
    (r"重大资产重组",   "bullish", True),
    (r"借壳",           "bullish", True),
    (r"回购",           "bullish", False),
    (r"增持",           "bullish", False),
    (r"分红",           "bullish", False),
    (r"派息",           "bullish", False),
    (r"营收.*增长",     "bullish", False),
    (r"中标",           "bullish", False),
    (r"签约",           "bullish", False),
    (r"合作协议",       "bullish", False),
    (r"战略合作",       "bullish", False),
    (r"新产品",         "bullish", False),
    (r"量产",           "bullish", False),
    (r"投产",           "bullish", False),
    (r"扩产",           "bullish", False),
    (r"政策利好",       "bullish", False),
    (r"行业.*景气",     "bullish", False),

    # --- 中性 ---
    (r"业绩预告",       "neutral", False),
    (r"业绩快报",       "neutral", False),
    (r"年报",           "neutral", False),
    (r"季报",           "neutral", False),
    (r"半年报",         "neutral", False),
    (r"净利润",         "neutral", False),
    (r"定增",           "neutral", False),
    (r"配股",           "neutral", False),
    (r"停牌",           "neutral", False),
    (r"复牌",           "neutral", False),
    (r"调研",           "neutral", False),
    (r"机构.*调研",     "neutral", False),
]

# strict 模式只用 extreme=True 的关键词
_EXTREME_RULES = [(p, s) for p, s, extreme in _KEYWORD_RULES if extreme]
_LOOSE_RULES = [(p, s) for p, s, _ in _KEYWORD_RULES]

def _compile_pattern(rules):
    return re.compile("|".join(p for p, _ in rules), re.IGNORECASE)

_EXTREME_RE = _compile_pattern(_EXTREME_RULES)
_LOOSE_RE = _compile_pattern(_LOOSE_RULES)

# 建立 pattern -> sentiment 映射（用于匹配后查情感）
_SENTIMENT_MAP: Dict[str, str] = {p: s for p, s, _ in _KEYWORD_RULES}


def _parse_trading_windows(raw: str) -> List[Tuple[time, time]]:
    """Parse trading window string like '08:15-16:30' or '08:15-12:00,12:30-16:30'."""
    windows: List[Tuple[time, time]] = []
    for segment in (raw or "").split(","):
        segment = segment.strip()
        if "-" not in segment:
            continue
        start_s, end_s = segment.split("-", 1)
        try:
            start_t = time(*[int(x) for x in start_s.strip().split(":")])
            end_t = time(*[int(x) for x in end_s.strip().split(":")])
            windows.append((start_t, end_t))
        except (ValueError, IndexError):
            logger.warning("Invalid trading window segment: %r, skipping", segment)
    return windows or [(time(8, 15), time(16, 30))]


def _is_within_trading_window(windows: List[Tuple[time, time]]) -> bool:
    """Check if current time falls within any of the configured windows."""
    now_t = datetime.now().time()
    for start, end in windows:
        if start <= now_t <= end:
            return True
    return False


def _compute_hash(url: str, title: str) -> str:
    """Compute a short hash for dedup from URL or title."""
    raw = (url or title or "").strip().encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _judge_significance_stub(
    news_items: List[SearchResult],
    mode: str = "loose",
) -> Optional[Dict[str, str]]:
    """
    Phase 1: 简单关键词过滤判断是否值得关注的事件。

    Args:
        mode: "strict" 仅极端事件, "loose" 包含常见经营动态。

    Returns:
        {"significant": True, "summary": "...", "matched_keyword": "...", "sentiment": "bullish|bearish|neutral"} if hit, else None.
    """
    rules = _EXTREME_RULES if mode == "strict" else _LOOSE_RULES
    for item in news_items:
        title = item.title or ""
        for pattern_str, sentiment in rules:
            if re.search(pattern_str, title, re.IGNORECASE):
                return {
                    "significant": True,
                    "summary": item.title,
                    "url": item.url,
                    "source": item.source,
                    "matched_keyword": re.search(pattern_str, title, re.IGNORECASE).group(),
                    "sentiment": sentiment,
                }
    return None


class NewsMonitor:
    """
    持仓新闻监控器。

    用法：
        monitor = NewsMonitor(config=config)
        monitor.run_once()  # 由 Scheduler 后台任务周期调用
    """

    def __init__(self, config: Optional[Config] = None):
        self.config = config or get_config()
        self._trading_windows = _parse_trading_windows(
            getattr(self.config, "news_monitor_trading_windows", "08:15-16:30")
        )
        # sensitivity: "strict" 仅极端事件, "loose" 包含常见经营动态
        self._sensitivity = getattr(self.config, "news_monitor_sensitivity", "loose")
        # 内存去重 set（本轮运行内不重复）
        self._seen_hashes: set = set()

        # 懒初始化的依赖
        self._search_service: Optional[SearchService] = None
        self._notification_service: Optional[NotificationService] = None

    def _get_search_service(self) -> Optional[SearchService]:
        if self._search_service is None:
            try:
                self._search_service = SearchService(
                    bocha_keys=self.config.bocha_api_keys,
                    tavily_keys=self.config.tavily_api_keys,
                    anspire_keys=self.config.anspire_api_keys,
                    brave_keys=self.config.brave_api_keys,
                    serpapi_keys=self.config.serpapi_keys,
                    minimax_keys=self.config.minimax_api_keys,
                    searxng_base_urls=self.config.searxng_base_urls,
                    searxng_public_instances_enabled=self.config.searxng_public_instances_enabled,
                    news_max_age_days=1,  # 只要最新新闻
                    news_strategy_profile="ultra_short",
                )
            except Exception as exc:
                logger.warning("NewsMonitor: 搜索服务初始化失败: %s", exc)
                self._search_service = None
        return self._search_service

    def _get_notification_service(self) -> NotificationService:
        if self._notification_service is None:
            self._notification_service = NotificationService()
        return self._notification_service

    # ------------------------------------------------------------------
    # 核心流程
    # ------------------------------------------------------------------

    def run_once(self) -> List[Dict[str, str]]:
        """
        一轮完整检查。由 Scheduler 后台任务调用。

        Returns:
            本轮触发的告警列表（可能为空）。
        """
        # 1. 检查运行时段
        if not _is_within_trading_window(self._trading_windows):
            logger.debug("[NewsMonitor] 当前不在运行时段，跳过")
            return []

        logger.info("[NewsMonitor] 开始轮询持仓新闻...")

        # 2. 获取持仓股票列表
        stock_list = self._get_portfolio_stocks()
        if not stock_list:
            logger.info("[NewsMonitor] 无持仓股票，跳过")
            return []

        logger.info("[NewsMonitor] 监控 %d 只持仓股: %s",
                     len(stock_list), [s[1] for s in stock_list])

        # 3. 搜索服务可用性检查
        search_svc = self._get_search_service()
        if search_svc is None or not search_svc.is_available:
            logger.warning("[NewsMonitor] 搜索服务不可用，跳过本轮")
            return []

        # 4. 逐只检查
        alerts: List[Dict[str, str]] = []
        for code, name in stock_list:
            try:
                alert = self._check_single_stock(search_svc, code, name)
                if alert:
                    alerts.append(alert)
            except Exception as exc:
                logger.warning("[NewsMonitor] %s(%s) 检查异常: %s", name, code, exc)

        if alerts:
            logger.info("[NewsMonitor] 本轮触发 %d 条告警", len(alerts))
        else:
            logger.debug("[NewsMonitor] 本轮无告警")

        return alerts

    # ------------------------------------------------------------------
    # 内部方法
    # ------------------------------------------------------------------

    def _get_portfolio_stocks(self) -> List[Tuple[str, str]]:
        """
        从持仓系统获取股票列表。PortfolioService 无数据时 fallback 到 STOCK_LIST。

        Returns:
            [(stock_code, stock_name), ...] 去重后的持仓股票。
        """
        # 优先尝试 PortfolioService
        result = self._get_portfolio_from_service()
        if result:
            return result

        # Fallback: 从 STOCK_LIST 配置读取
        return self._get_portfolio_from_config()

    def _get_portfolio_from_service(self) -> List[Tuple[str, str]]:
        """从 PortfolioService 获取持仓。"""
        try:
            from src.services.portfolio_service import PortfolioService

            svc = PortfolioService()
            snapshot = svc.get_portfolio_snapshot()
            seen_codes: set = set()
            result: List[Tuple[str, str]] = []

            for account in snapshot.get("accounts", []):
                for pos in account.get("positions", []):
                    symbol = pos.get("symbol", "")
                    if not symbol or symbol in seen_codes:
                        continue
                    seen_codes.add(symbol)
                    name = pos.get("name") or pos.get("stock_name") or symbol
                    result.append((symbol, name))

            return result
        except Exception:
            return []

    def _get_portfolio_from_config(self) -> List[Tuple[str, str]]:
        """从 STOCK_LIST 配置读取股票列表，用 akshare 获取中文名称。"""
        stock_list = getattr(self.config, "stock_list", "")
        if not stock_list:
            logger.info("[NewsMonitor] STOCK_LIST 为空，跳过")
            return []

        # 兼容 list 和逗号分隔字符串两种格式
        if isinstance(stock_list, str):
            codes = [s.strip() for s in stock_list.split(",") if s.strip()]
        else:
            codes = [str(s).strip() for s in stock_list if str(s).strip()]

        if not codes:
            return []

        # 用 akshare 批量获取股票名称
        name_map: Dict[str, str] = {}
        try:
            import akshare as ak
            for code in codes:
                try:
                    df = ak.stock_individual_info_em(symbol=code)
                    row = df[df["item"] == "股票简称"]
                    if not row.empty:
                        name_map[code] = str(row.iloc[0]["value"])
                except Exception:
                    pass
        except ImportError:
            logger.debug("[NewsMonitor] akshare 未安装，名称获取跳过")

        result: List[Tuple[str, str]] = []
        for code in codes:
            name = name_map.get(code, code)
            result.append((code, name))

        logger.info("[NewsMonitor] 持仓名称映射: %s", {c: n for c, n in result if n != c})
        return result

    def _check_single_stock(
        self,
        search_svc: SearchService,
        code: str,
        name: str,
    ) -> Optional[Dict[str, str]]:
        """检查单只股票的新闻，返回告警信息或 None。"""

        # 搜索新闻（只要最近的 3 条）
        response = search_svc.search_stock_news(
            stock_code=code,
            stock_name=name,
            max_results=3,
        )

        if not response.success or not response.results:
            logger.debug("[NewsMonitor] %s(%s) 无新闻结果", name, code)
            return None

        # 去重过滤
        new_items: List[SearchResult] = []
        for item in response.results:
            h = _compute_hash(item.url, item.title)
            if h not in self._seen_hashes:
                new_items.append(item)
                self._seen_hashes.add(h)

        if not new_items:
            logger.debug("[NewsMonitor] %s(%s) 新闻均已推送过", name, code)
            return None

        # 关键词判断极端事件
        judgment = _judge_significance_stub(new_items, mode=self._sensitivity)
        if not judgment:
            logger.debug("[NewsMonitor] %s(%s) 未命中极端事件关键词", name, code)
            return None

        # 构造告警
        alert = {
            "stock_code": code,
            "stock_name": name,
            "summary": judgment["summary"],
            "url": judgment.get("url", ""),
            "source": judgment.get("source", ""),
            "sentiment": judgment.get("sentiment", "neutral"),
            "matched_keyword": judgment.get("matched_keyword", ""),
        }

        # 推送飞书
        self._push_alert(alert, new_items)

        return alert

    def _push_alert(
        self,
        alert: Dict[str, str],
        news_items: List[SearchResult],
    ) -> None:
        """构造消息并推送飞书。"""
        code = alert["stock_code"]
        name = alert["stock_name"]
        summary = alert["summary"]
        sentiment = alert.get("sentiment", "neutral")

        # 情感标签
        sentiment_emoji = {"bullish": "📈", "bearish": "📉", "neutral": "📊"}
        sentiment_label = {"bullish": "利好", "bearish": "利空", "neutral": "中性"}
        emoji = sentiment_emoji.get(sentiment, "📊")
        label = sentiment_label.get(sentiment, "中性")

        # 构造新闻列表文本
        news_lines = []
        for i, item in enumerate(news_items[:3], 1):
            news_lines.append(f"{i}. {item.title} ({item.source})")

        content = (
            f"🚨 **持仓快讯 | {name} ({code})**\n"
            f"{emoji} {label} | 关键词: {alert.get('matched_keyword', '')}\n\n"
            f"📰 {summary}\n\n"
            f"相关新闻：\n" + "\n".join(news_lines)
        )

        alert_text = NotificationBuilder.build_simple_alert(
            title=f"持仓快讯 | {name}",
            content=content,
            alert_type="warning" if sentiment == "bearish" else "info",
        )

        notifier = self._get_notification_service()
        sent = notifier.send(alert_text)
        if sent:
            logger.info("[NewsMonitor] 已推送告警: %s(%s) [%s] - %s", name, code, label, summary)
        else:
            logger.warning("[NewsMonitor] 推送失败: %s(%s)", name, code)
