# -*- coding: utf-8 -*-
"""
熬鹰资本（币安带单 + 推特/X发帖）全功能云端常驻监控程序
同时并发运行：
1. 币安合约带单监控 (BinanceTradeMonitor)
2. 推特/X 发帖监控 (TwitterMonitor)
3. HTTP 健康探针服务 (HealthCheck Server，默认监听环境变量 PORT 或 8080，防云平台休眠)
"""

import os
import sys
import time
import logging
import threading

# 导入两大监控器核心业务
from monitor_aoying import BinanceTradeMonitor, start_health_server, WEB_PORT
from monitor_x import TwitterMonitor

# 日志输出配置
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("CloudMain")


def run_binance_worker():
    """币安带单监控守护线程"""
    while True:
        try:
            logger.info("🚀 [云端] 正在启动币安带单监控工作线程...")
            bm = BinanceTradeMonitor()
            bm.run()
        except Exception as e:
            logger.error(f"❌ 币安带单监控线程异常退出: {e}，5秒后自动重新拉起...", exc_info=True)
            time.sleep(5)


def run_twitter_worker():
    """推特发帖监控守护线程"""
    while True:
        try:
            logger.info("🚀 [云端] 正在启动推特/X发帖监控工作线程...")
            tm = TwitterMonitor()
            tm.run()
        except Exception as e:
            logger.error(f"❌ 推特监控线程异常退出: {e}，5秒后自动重新拉起...", exc_info=True)
            time.sleep(5)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", WEB_PORT))

    logger.info("=" * 60)
    logger.info("🌟 熬鹰资本 双监控云端守护程序已启动 🌟")
    logger.info(f"   HTTP 健康检查端口: {port}")
    logger.info(f"   币安带单交易员: 熬鹰资本 (portfolioId: 5075281354358777856)")
    logger.info(f"   推特监控账号: @thankUcrypto (allincrypto)")
    logger.info("=" * 60)

    # 1. 启动 Web 探针端口服务（供云端保活与健康检查）
    start_health_server(port)

    # 2. 并发拉起币安带单监控子线程
    t_binance = threading.Thread(target=run_binance_worker, daemon=True, name="Worker-Binance")
    t_binance.start()

    # 3. 并发拉起推特发帖监控子线程
    t_twitter = threading.Thread(target=run_twitter_worker, daemon=True, name="Worker-Twitter")
    t_twitter.start()

    # 主线程维持常驻
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        logger.info("云端程序已手动终止。")
