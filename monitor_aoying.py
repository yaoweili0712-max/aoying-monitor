# -*- coding: utf-8 -*-
"""
熬鹰资本（Binance 合约带单交易员）实时交易监控与微信推送脚本
【支持独立后台常驻运行，关掉 Antigravity 窗口不中断】
特性：
1. 优先调用币安 order-history 接口，聚合计算 60 秒内拆单碎片（总数量、总价值、加权均价）
2. 2 秒防漏单延迟撮合机制，防止大单拆碎刷屏
3. PushPlus 微信外层直显：
   - title: {方向} {symbol} @{avg_price} (如: 🟢开多 BTCUSDT @63837.89)
   - content 首行: 数量: {total_qty} | 总价值: {total_value}U (| 盈亏: {profit}U)
4. 双通道日志系统：同时输出到控制台与当前目录下的 monitor.log 文件
5. 内置轻量级 HTTP 健康探针 (PORT 8080)
"""

import os
import sys
import time
import json
import logging
import threading
import requests
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional

# 确保脚本工作目录为当前脚本所在绝对目录
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

# 禁用 Windows 控制台“快速编辑模式”（彻底解决鼠标点击黑框导致窗口标题变“选择”并挂起程序的问题）
if sys.platform == "win32":
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        hStdIn = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE = -10
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(hStdIn, ctypes.byref(mode)):
            kernel32.SetConsoleMode(hStdIn, (mode.value & ~0x0040) | 0x0080)
    except Exception:
        pass

# ==================== 1. 核心配置参数 ====================
TRADER_NAME = os.environ.get("TRADER_NAME", "熬鹰资本")
PORTFOLIO_ID = os.environ.get("PORTFOLIO_ID", "5075281354358777856")
PUSHPLUS_TOKEN = os.environ.get("PUSHPLUS_TOKEN", "dba590e28e104e1db60f423dc0aa5ae9")
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "6"))
WEB_PORT = int(os.environ.get("PORT", "8080"))

# 币安接口地址（优先 order-history 对齐 App 页面，备选 trade-history）
BINANCE_ORDER_URLS = [
    "https://www.binance.info/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history",
    "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/order-history"
]

BINANCE_TRADE_URLS = [
    "https://www.binance.info/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/trade-history",
    "https://www.binance.com/bapi/futures/v1/friendly/future/copy-trade/lead-portfolio/trade-history"
]

# 候选网络连接模式（优先强制纯直连，彻底规避 Windows 系统代理残留或 VPN 意外断开导致的死连接）
CANDIDATE_CONNECTION_MODES = [
    {
        "name": "国内纯直连 (绕过系统代理/VPN残留)",
        "proxies": {"http": "", "https": ""}
    },
    {
        "name": "系统默认网络 (跟随Windows系统代理)",
        "proxies": None
    },
    {
        "name": "PulseVPN代理 (7892)",
        "proxies": {"http": "http://127.0.0.1:7892", "https": "http://127.0.0.1:7892"}
    },
    {
        "name": "Clash代理 (7890)",
        "proxies": {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"}
    },
    {
        "name": "v2rayN代理 (10809)",
        "proxies": {"http": "http://127.0.0.1:10809", "https": "http://127.0.0.1:10809"}
    },
    {
        "name": "v2rayN代理 (10808)",
        "proxies": {"http": "http://127.0.0.1:10808", "https": "http://127.0.0.1:10808"}
    },
    {
        "name": "备用代理 (7897)",
        "proxies": {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"}
    }
]

# PushPlus 接口
PUSHPLUS_URL = "http://www.pushplus.plus/send"

# 请求头
REQ_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "clienttype": "web"
}

# ==================== 2. 双通道日志输出配置 ====================
log_file = os.path.join(BASE_DIR, "monitor.log")
log_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)
root_logger.handlers.clear()

# 1. 自动即时刷盘文件日志 Handler
class FlushingFileHandler(logging.FileHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()

file_handler = FlushingFileHandler(log_file, encoding="utf-8")
file_handler.setFormatter(log_formatter)
root_logger.addHandler(file_handler)

# 2. 控制台 Handler (仅当处于控制台环境 sys.stdout 非空时启用，避免 pythonw.exe 崩溃)
if sys.stdout is not None:
    try:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(log_formatter)
        root_logger.addHandler(console_handler)
    except Exception:
        pass

logger = logging.getLogger("AoyingMonitor")

# 北京时间时区 (UTC+8)
TZ_BEIJING = timezone(timedelta(hours=8))


def format_beijing_time(timestamp_ms: int) -> str:
    """将毫秒时间戳转换为北京时间字符串"""
    try:
        dt = datetime.fromtimestamp(timestamp_ms / 1000.0, tz=TZ_BEIJING)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(timestamp_ms)


def format_num(val) -> str:
    """格式化数字输出，去除末尾无意义的 .0"""
    try:
        f = float(val)
        if f.is_integer():
            return str(int(f))
        return f"{f:g}"
    except Exception:
        return str(val)


def parse_action(side: str, position_side: str) -> str:
    """
    判断操作方向：
    - BUY + LONG   -> 🟢开多
    - SELL + LONG  -> 🔵平多
    - SELL + SHORT -> 🔴开空
    - BUY + SHORT  -> 🟡平空
    - 若 positionSide 为 BOTH，则 BUY 为 🟢买入，SELL 为 🔴卖出
    """
    s = (side or "").upper()
    pos = (position_side or "").upper()

    if s == "BUY" and pos == "LONG":
        return "🟢开多"
    elif s == "SELL" and pos == "LONG":
        return "🔵平多"
    elif s == "SELL" and pos == "SHORT":
        return "🔴开空"
    elif s == "BUY" and pos == "SHORT":
        return "🟡平空"
    elif pos == "BOTH":
        if s == "BUY":
            return "🟢买入"
        elif s == "SELL":
            return "🔴卖出"
    
    return f"{s}({pos})"


def get_raw_order_id(order: Dict[str, Any]) -> str:
    """为单笔原始订单生成唯一标识"""
    otime = order.get("orderTime") or order.get("time") or ""
    symbol = order.get("symbol", "")
    qty = order.get("executedQty") or order.get("qty") or ""
    price = order.get("avgPrice") or order.get("price") or ""
    side = order.get("side", "")
    pos = order.get("positionSide", "")
    return f"{otime}_{symbol}_{price}_{qty}_{side}_{pos}"


def group_orders(raw_orders: List[Dict[str, Any]], time_window_ms: int = 60000) -> List[Dict[str, Any]]:
    """
    聚合计算逻辑：
    将同一分钟内（相差 60 秒以内）、相同 symbol、相同 side 和 positionSide 的碎片聚合计算：
    - total_qty = sum(qty)
    - total_value = sum(qty * price)
    - avg_price = total_value / total_qty
    - total_profit = sum(pnl)
    """
    if not raw_orders:
        return []

    sorted_orders = sorted(raw_orders, key=lambda x: int(x.get("orderTime") or x.get("time") or 0))
    groups: List[Dict[str, Any]] = []

    for item in sorted_orders:
        symbol = item.get("symbol", "")
        side = item.get("side", "")
        pos = item.get("positionSide", "")
        otime = int(item.get("orderTime") or item.get("time") or 0)
        qty = float(item.get("executedQty") or item.get("qty") or 0)
        price = float(item.get("avgPrice") or item.get("price") or 0)
        pnl = float(item.get("totalPnl") or item.get("realizedProfit") or 0)

        merged = False
        if groups:
            last = groups[-1]
            if (last["symbol"] == symbol and
                last["side"] == side and
                last["positionSide"] == pos and
                abs(otime - last["max_time"]) <= time_window_ms):
                
                last["orders"].append(item)
                last["max_time"] = max(last["max_time"], otime)
                last["min_time"] = min(last["min_time"], otime)
                last["total_qty"] += qty
                last["total_value"] += qty * price
                last["total_profit"] += pnl
                if last["total_qty"] > 0:
                    last["avg_price"] = last["total_value"] / last["total_qty"]
                merged = True

        if not merged:
            groups.append({
                "symbol": symbol,
                "side": side,
                "positionSide": pos,
                "min_time": otime,
                "max_time": otime,
                "total_qty": qty,
                "total_value": qty * price,
                "total_profit": pnl,
                "avg_price": price,
                "orders": [item]
            })

    return groups


# ==================== 3. 云端/本地 HTTP 探针服务 ====================
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-type", "application/json; charset=utf-8")
        self.end_headers()

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "application/json; charset=utf-8")
        self.end_headers()
        res_data = {
            "status": "online",
            "trader": TRADER_NAME,
            "portfolioId": PORTFOLIO_ID,
            "timestamp": int(time.time()),
            "beijing_time": datetime.now(TZ_BEIJING).strftime("%Y-%m-%d %H:%M:%S")
        }
        self.wfile.write(json.dumps(res_data, ensure_ascii=False).encode("utf-8"))

    def log_message(self, format, *args):
        return


def start_health_server(port: int):
    try:
        server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        logger.info(f"🌐 HTTP 探针服务已在后台启动 (端口: {port})")
    except Exception as e:
        logger.warning(f"探针端口占用或启动跳过: {e}")


# ==================== 4. 监控主业务逻辑 ====================
class BinanceTradeMonitor:
    def __init__(self):
        self.active_proxies: Optional[Dict[str, str]] = {"http": "", "https": ""}
        self.active_mode_name: str = "国内纯直连"
        self.active_order_url: str = BINANCE_ORDER_URLS[0]
        self.active_trade_url: str = BINANCE_TRADE_URLS[0]
        self.seen_order_ids: set = set()
        self.consecutive_errors: int = 0

    def detect_working_connection(self) -> bool:
        """自动检测网络连接（国内纯直连优先，代理自适应备选）"""
        logger.info("🔍 开始检测币安接口网络连接（直连与代理自适应探测）...")
        payload = {
            "pageNumber": 1,
            "pageSize": 1,
            "portfolioId": PORTFOLIO_ID
        }

        for mode in CANDIDATE_CONNECTION_MODES:
            mode_name = mode["name"]
            proxies = mode["proxies"]
            
            for url in BINANCE_ORDER_URLS:
                try:
                    resp = requests.post(
                        url,
                        json=payload,
                        headers=REQ_HEADERS,
                        proxies=proxies,
                        timeout=3
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        if data.get("code") == "000000" and data.get("success") is True:
                            self.active_proxies = proxies
                            self.active_mode_name = mode_name
                            self.active_order_url = url
                            logger.info(f"✅ 网络检测成功！连接方式: 【{mode_name}】，接口地址: {url}")
                            return True
                except Exception:
                    continue

        logger.error("❌ 网络探测未通，请检查电脑网络是否连接！")
        return False

    def fetch_raw_orders(self, page_size: int = 50) -> Optional[List[Dict[str, Any]]]:
        """优先拉取 order-history，备选 trade-history"""
        payload = {
            "pageNumber": 1,
            "pageSize": page_size,
            "portfolioId": PORTFOLIO_ID
        }
        proxies = self.active_proxies

        # 1. 优先尝试 order-history
        urls_to_try = [self.active_order_url] + [u for u in BINANCE_ORDER_URLS if u != self.active_order_url]
        for url in urls_to_try:
            try:
                resp = requests.post(url, json=payload, headers=REQ_HEADERS, proxies=proxies, timeout=5)
                if resp.status_code == 200:
                    res_json = resp.json()
                    if res_json.get("code") == "000000" and res_json.get("success") is True:
                        self.consecutive_errors = 0
                        self.active_order_url = url
                        data = res_json.get("data") or {}
                        orders = data.get("list") or []
                        if orders:
                            return orders
            except Exception:
                continue

        # 2. 备用尝试 trade-history
        trade_urls = [self.active_trade_url] + [u for u in BINANCE_TRADE_URLS if u != self.active_trade_url]
        for url in trade_urls:
            try:
                resp = requests.post(url, json=payload, headers=REQ_HEADERS, proxies=proxies, timeout=5)
                if resp.status_code == 200:
                    res_json = resp.json()
                    if res_json.get("code") == "000000" and res_json.get("success") is True:
                        self.consecutive_errors = 0
                        self.active_trade_url = url
                        data = res_json.get("data") or {}
                        return data.get("list") or []
            except Exception:
                continue

        self.consecutive_errors += 1
        if self.consecutive_errors >= 3:
            logger.warning("⚠️ 连续请求失败 3 次，重新自适应探测网络连接...")
            self.detect_working_connection()
            self.consecutive_errors = 0

        return None

    def push_to_wechat(self, title: str, content: str) -> bool:
        """通过 PushPlus 发送 txt 纯文本消息"""
        payload = {
            "token": PUSHPLUS_TOKEN,
            "title": title,
            "content": content,
            "template": "txt"
        }

        # 1. 优先纯直连（完全绕过本地死代理，国内 PushPlus 极速秒达）
        try:
            resp = requests.post(
                PUSHPLUS_URL,
                json=payload,
                timeout=8,
                proxies={"http": "", "https": ""}
            )
            res_json = resp.json()
            if res_json.get("code") == 200:
                logger.info(f"📨 微信推送成功: {title}")
                return True
            else:
                logger.warning(f"PushPlus 推送返回异常: {res_json}")
        except Exception as e:
            logger.warning(f"PushPlus 纯直连异常: {e}，尝试使用备用通道重试...")
            try:
                resp = requests.post(PUSHPLUS_URL, json=payload, timeout=8, proxies=self.active_proxies)
                if resp.json().get("code") == 200:
                    logger.info(f"📨 微信推送成功(备用重试): {title}")
                    return True
            except Exception as e2:
                logger.error(f"PushPlus 重试仍失败: {e2}")

        return False

    def build_message(self, group: Dict[str, Any], is_startup: bool = False) -> tuple[str, str]:
        """排版合并后的交易汇总消息"""
        symbol = group.get("symbol", "未知")
        side = group.get("side", "")
        position_side = group.get("positionSide", "")
        action_text = parse_action(side, position_side)

        total_qty = group.get("total_qty", 0.0)
        avg_price = group.get("avg_price", 0.0)
        total_value = group.get("total_value", 0.0)
        total_profit = group.get("total_profit", 0.0)
        beijing_time = format_beijing_time(group.get("max_time", 0))

        qty_str = format_num(round(total_qty, 4))
        avg_price_str = f"{avg_price:.2f}"

        # 1. 标题（外层工单名称显示: {方向} {symbol} @{avg_price}）
        title = f"{action_text} {symbol} @{avg_price_str}"

        # 2. 第一行核心汇总（外层卡片设备名称/摘要直览）
        if abs(total_profit) > 1e-6:
            sign = "+" if total_profit > 0 else ""
            line1 = f"数量: {qty_str} | 总价值: {total_value:,.2f}U | 盈亏: {sign}{total_profit:,.2f}U"
        else:
            line1 = f"数量: {qty_str} | 总价值: {total_value:,.2f}U"

        # 详细文本内容（第二行起）
        lines = [
            line1,
            "",
            f"🦅 交易员：{TRADER_NAME}",
            f"交易标的：{symbol} 永续合约",
            f"操作方向：{action_text}",
            f"成交均价：{avg_price:,.2f} USDT",
            f"成交数量：{qty_str}",
            f"成交总值：{total_value:,.2f} USDT",
        ]
        if abs(total_profit) > 1e-6:
            sign = "+" if total_profit > 0 else ""
            lines.append(f"已实现盈亏：{sign}{total_profit:,.2f} USDT")

        lines.append(f"成交时间：{beijing_time} (北京时间)")
        
        sub_count = len(group.get("orders", []))
        if sub_count > 1:
            lines.append(f"撮合碎片：已自动合并同一分钟内 {sub_count} 笔拆单")

        # 追加系统实时时间戳，彻底避免 PushPlus '请勿频繁推送相同内容' 过滤
        current_time_str = datetime.now(TZ_BEIJING).strftime("%H:%M:%S")
        if is_startup:
            lines.extend(["", f"⏱️ 状态：系统启动验证成功 [时间 {current_time_str}]"])
        else:
            lines.extend(["", f"⏱️ 状态：实时成交监控提醒 [时间 {current_time_str}]"])

        content = "\n".join(lines)
        return title, content

    def run(self):
        """主监控循环"""
        logger.info("=" * 60)
        logger.info(f"🚀 启动币安合约带单监控系统（独立后台常驻版）")
        logger.info(f"   交易员: {TRADER_NAME}")
        logger.info(f"   portfolioId: {PORTFOLIO_ID}")
        logger.info(f"   轮询频率: 每 {POLL_INTERVAL} 秒 (+2秒聚合防漏等待)")
        logger.info("=" * 60)

        # 启动轻量探针
        start_health_server(WEB_PORT)

        # 1. 网络连接检测
        if not self.detect_working_connection():
            logger.error("无法连接币安接口，请检查网络设置。")
            return

        # 2. 首次启动初始化已成交历史
        logger.info("📥 正在拉取历史订单以初始化去重集合（pageSize=50）...")
        initialized = False
        initial_orders = self.fetch_raw_orders(page_size=50)
        if initial_orders:
            logger.info(f"已成功拉取到 {len(initial_orders)} 条历史订单记录。")
            for o in initial_orders:
                oid = get_raw_order_id(o)
                self.seen_order_ids.add(oid)
            initialized = True

            # 聚合历史订单并发送启动确认
            groups = group_orders(initial_orders)
            if groups:
                latest_group = groups[-1]
                title, content = self.build_message(latest_group, is_startup=True)
                logger.info(f"🚀 发送启动确认测试到微信: {title}")
                self.push_to_wechat(title, content)

        logger.info("🎯 初始化完成，正式进入 6 秒实时增量监控循环...")

        # 3. 循环轮询
        while True:
            try:
                time.sleep(POLL_INTERVAL)
                orders = self.fetch_raw_orders(page_size=50)
                if not orders:
                    continue

                if not initialized:
                    for o in orders:
                        self.seen_order_ids.add(get_raw_order_id(o))
                    initialized = True
                    logger.info(f"📥 延迟初始化完成：已静默收录 {len(orders)} 条历史订单，不重复推送老单。")
                    continue

                # 检查是否有未处理过的新订单
                has_new = any(get_raw_order_id(o) not in self.seen_order_ids for o in orders)

                if has_new:
                    logger.info("⚡ 检测到新成交！防漏等待 2 秒以确保同批次碎片全部撮合完毕...")
                    time.sleep(2)
                    
                    # 二次拉取，获取完整的聚合碎片
                    updated_orders = self.fetch_raw_orders(page_size=50)
                    if updated_orders:
                        orders = updated_orders

                    # 筛选所有未推送过的新订单
                    unseen_orders = [o for o in orders if get_raw_order_id(o) not in self.seen_order_ids]
                    if unseen_orders:
                        # 进行 60 秒时间窗口与方向聚合
                        new_groups = group_orders(unseen_orders)
                        logger.info(f"🔔 成功聚合出 {len(new_groups)} 笔完整总单，开始推送到微信...")

                        for g in new_groups:
                            title, content = self.build_message(g)
                            self.push_to_wechat(title, content)
                            for sub_o in g.get("orders", []):
                                self.seen_order_ids.add(get_raw_order_id(sub_o))
                            time.sleep(0.5)

                if len(self.seen_order_ids) > 3000:
                    self.seen_order_ids = set(list(self.seen_order_ids)[-1500:])

            except KeyboardInterrupt:
                logger.info("🛑 监控程序已手动退出。")
                break
            except Exception as e:
                logger.error(f"轮询异常: {e}", exc_info=True)
                time.sleep(3)


if __name__ == "__main__":
    try:
        monitor = BinanceTradeMonitor()
        monitor.run()
    except Exception as e:
        logger.critical(f"程序异常崩溃: {e}", exc_info=True)
        time.sleep(10)
