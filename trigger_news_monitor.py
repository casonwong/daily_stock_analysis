#!/usr/bin/env python3
"""手动触发一次新闻监控，验证功能是否正常。"""
import sys
import os
import logging

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["NEWS_MONITOR_ENABLED"] = "true"

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("test_trigger")

def main():
    from src.config import get_config
    from src.news_monitor import NewsMonitor

    config = get_config()
    logger.info("NEWS_MONITOR_ENABLED = %s", config.news_monitor_enabled)
    logger.info("NEWS_MONITOR_INTERVAL_MINUTES = %s", config.news_monitor_interval_minutes)
    logger.info("NEWS_MONITOR_TRADING_WINDOWS = %s", config.news_monitor_trading_windows)

    monitor = NewsMonitor(config=config)
    logger.info("=== 开始触发新闻监控 ===")
    alerts = monitor.run_once()
    logger.info("=== 触发完成，共 %d 条告警 ===", len(alerts))
    for a in alerts:
        logger.info("告警: %s", a)

if __name__ == "__main__":
    main()
