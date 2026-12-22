# -*- coding: utf-8 -*-
"""
熬鹰资本（Twitter / X @thankUcrypto）实时发帖推文监控与微信推送脚本
特性：
1. 监控博主：@thankUcrypto（allincrypto 熬鹰资本）
2. 零 API Key / 零账号登录：基于全球实时 RSS/Atom 同步流
3. 网络自适应：支持海外/直连网络，若直连受阻自动自适应本地代理（PulseVPN 7892 / Clash 7890 等）
4. 毫秒级防漏：首次启动发最新一笔推文确认，后续每 15 秒轮询，新发推秒级推送到微信
5. 微信外层卡片优化：
   - title: 🐦【熬鹰发推】{推文前20字简述...}
   - content 首行: 时间: {时间} | 来源: X (@thankUcrypto)
   - 详细正文: 包含完整推文内容与原始 X.com 访问链接
"""

import os
import sys
import time
import html
import re
import logging
import requests
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any, Optional

# 确保以脚本所在绝对路径运行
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
TWITTER_USER = "thankUcrypto"
AUTHOR_NAME = "allincrypto 熬鹰资本"
PUSHPLUS_TOKEN = "dba590e28e104e1db60f423dc0aa5ae9"
POLL_INTERVAL = 45  # 轮询间隔（秒），45秒既能及时抓推又可防止云端共享IP被限流

# 数据源列表（首选与备用）
FEED_URLS = [
    f"https://fxtwitter.com/{TWITTER_USER}/feed.xml",
    f"https://api.fxtwitter.com/{TWITTER_USER}/feed.xml"
]

# 候选网络连接模式（优先强制纯直连，备选本地各主流代理端口）
CANDIDATE_CONNECTION_MODES = [
    {
        "name": "国内纯直连 (绕过系统代理/VPN残留)",
        "proxies": {"http": "", "https": ""}
    },
    {
        "name": "PulseVPN代理 (7892)",
        "proxies": {"http": "http://127.0.0.1:7892", "https": "http://127.0.0.1:7892"}
    },
    {
        "name": "系统默认网络 (跟随Windows系统代理)",
        "proxies": None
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

PUSHPLUS_URL = "http://www.pushplus.plus/send"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml, */*"
}

# ==================== 2. 日志系统配置 ====================
log_file = os.path.join(BASE_DIR, "x_monitor.log")
log_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)
root_logger.handlers.clear()

class FlushingFileHandler(logging.FileHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()

file_handler = FlushingFileHandler(log_file, encoding="utf-8")
file_handler.setFormatter(log_formatter)
root_logger.addHandler(file_handler)

if sys.stdout is not None:
    try:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(log_formatter)
        root_logger.addHandler(console_handler)
    except Exception:
        pass

logger = logging.getLogger("XMonitor")

# 北京时间时区 (UTC+8)
TZ_BEIJING = timezone(timedelta(hours=8))


def clean_html_text(raw_html: str) -> str:
    """将 HTML 格式转换为整洁易读的纯文本"""
    if not raw_html:
        return ""
    text = re.sub(r'<br\s*/?>', '\n', raw_html)
    text = re.sub(r'</p>', '\n\n', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = html.unescape(text)
    # 规整多个连续空行为两个换行
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def parse_pubdate(pub_date_str: str) -> str:
    """将 GMT 格式的 RFC 822 时间转换为北京时间"""
    try:
        dt = parsedate_to_datetime(pub_date_str).astimezone(TZ_BEIJING)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return pub_date_str or datetime.now(TZ_BEIJING).strftime("%Y-%m-%d %H:%M:%S")


class TwitterMonitor:
    def __init__(self):
        self.active_proxies: Optional[Dict[str, str]] = {"http": "", "https": ""}
        self.active_mode_name: str = "国内纯直连"
        self.seen_guids: set = set()
        self.consecutive_errors: int = 0

    def detect_working_connection(self) -> bool:
        """检测可用的网络连接"""
        logger.info("🔍 开始检测 X (Twitter) 推文同步流网络连接...")
        for mode in CANDIDATE_CONNECTION_MODES:
            mode_name = mode["name"]
            proxies = mode["proxies"]
            try:
                resp = requests.get(FEED_URLS[0], headers=HEADERS, proxies=proxies, timeout=5)
                if resp.status_code == 200 and "<rss" in resp.text:
                    self.active_proxies = proxies
                    self.active_mode_name = mode_name
                    logger.info(f"✅ 推特同步流连接成功！连接方式: 【{mode_name}】")
                    return True
            except Exception:
                continue

        logger.error("❌ 无法连接推特同步流，请检查网络或代理客户端（如 PulseVPN 7892/Clash 7890）是否开启！")
        return False

    def fetch_latest_tweets(self) -> Optional[List[Dict[str, Any]]]:
        """拉取最新推文列表"""
        proxies = self.active_proxies

        for url in FEED_URLS:
            try:
                resp = requests.get(url, headers=HEADERS, proxies=proxies, timeout=8)
                if resp.status_code == 200 and "<rss" in resp.text:
                    self.consecutive_errors = 0
                    root = ET.fromstring(resp.text)
                    channel = root.find("channel")
                    if channel is None:
                        continue
                    
                    items = channel.findall("item")
                    tweets = []
                    for item in items:
                        guid = item.find("guid").text if item.find("guid") is not None else ""
                        link = item.find("link").text if item.find("link") is not None else ""
                        pub_date = item.find("pubDate").text if item.find("pubDate") is not None else ""
                        desc = item.find("description").text if item.find("description") is not None else ""
                        raw_title = item.find("title").text if item.find("title") is not None else ""

                        clean_content = clean_html_text(desc or raw_title)
                        beijing_time = parse_pubdate(pub_date)

                        tweets.append({
                            "guid": guid or link,
                            "link": link,
                            "time": beijing_time,
                            "raw_time": pub_date,
                            "content": clean_content
                        })
                    return tweets
            except Exception as e:
                continue

        self.consecutive_errors += 1
        if self.consecutive_errors >= 3:
            logger.warning("⚠️ 连续请求失败，正在自适应重新探测网络连接...")
            self.detect_working_connection()
            self.consecutive_errors = 0

        return None

    def push_to_wechat(self, title: str, content: str) -> bool:
        """发送 PushPlus 纯文本微信卡片"""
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
            logger.warning(f"PushPlus 直连推送异常: {e}，尝试使用当前活动通道重试...")
            try:
                resp = requests.post(PUSHPLUS_URL, json=payload, timeout=8, proxies=self.active_proxies)
                if resp.json().get("code") == 200:
                    logger.info(f"📨 微信推送成功(备用重试): {title}")
                    return True
            except Exception as e2:
                logger.error(f"PushPlus 备用重试亦失败: {e2}")
        return False

    def build_message(self, tweet: Dict[str, Any], is_startup: bool = False) -> tuple[str, str]:
        """排版推文消息"""
        content_text = tweet.get("content", "").strip()
        link = tweet.get("link", f"https://x.com/{TWITTER_USER}")
        bj_time = tweet.get("time", "")

        # 截取前 20 个字作为标题摘要
        first_line_preview = content_text.replace("\n", " ")
        snippet = (first_line_preview[:22] + "...") if len(first_line_preview) > 22 else first_line_preview

        if is_startup:
            title = f"🐦【监控已启动】熬鹰最新推文"
        else:
            title = f"🐦【熬鹰发推】{snippet}"

        now_time = datetime.now(TZ_BEIJING).strftime("%H:%M:%S")

        # 详细文本内容（首行为外层直览摘要）
        lines = [
            f"时间: {bj_time} | 来源: X (@{TWITTER_USER})",
            "",
            f"🦅 博主：{AUTHOR_NAME} (@{TWITTER_USER})",
            f"🕒 发布时间：{bj_time} (北京时间)",
            f"🔗 推文链接：{link}",
            "",
            "📝 推文详情：",
            content_text,
            "",
            f"⏱️ 状态：X 实时监控中 [系统时间 {now_time}]"
        ]
        return title, "\n".join(lines)

    def run(self):
        """主轮询循环"""
        logger.info("=" * 60)
        logger.info(f"🚀 启动推特发帖监控系统: @{TWITTER_USER} ({AUTHOR_NAME})")
        logger.info(f"   目标主页: https://x.com/{TWITTER_USER}")
        logger.info(f"   轮询频率: 每 {POLL_INTERVAL} 秒")
        logger.info("=" * 60)

        # 1. 建立网络连接（若被临时限流则等待后重试，不退出）
        while not self.detect_working_connection():
            logger.warning("⏳ 推特同步流暂不可用（可能被临时限流或未开代理），60 秒后自动重试...")
            time.sleep(60)

        # 2. 首次启动初始化去重集合
        logger.info("📥 正在拉取博主历史推文以初始化去重集合...")
        initialized = False
        initial_tweets = self.fetch_latest_tweets()
        if initial_tweets:
            logger.info(f"已成功拉取到 {len(initial_tweets)} 篇最新推文。")
            for t in initial_tweets:
                self.seen_guids.add(t["guid"])
            initialized = True

            # 取最新一条发送启动验证卡片到微信
            latest = initial_tweets[0]
            title, content = self.build_message(latest, is_startup=True)
            logger.info(f"🚀 发送启动测试消息到微信: {title}")
            self.push_to_wechat(title, content)

        logger.info(f"🎯 初始化完成，正式进入 {POLL_INTERVAL} 秒实时推文监听循环...")

        # 3. 轮询循环
        while True:
            try:
                time.sleep(POLL_INTERVAL)
                tweets = self.fetch_latest_tweets()
                if not tweets:
                    continue

                if not initialized:
                    for t in tweets:
                        self.seen_guids.add(t["guid"])
                    initialized = True
                    logger.info(f"📥 延迟初始化完成：已静默收录 {len(tweets)} 篇历史推文。")
                    continue

                # 筛选未推送过的新推文
                new_tweets = []
                for t in tweets:
                    if t["guid"] not in self.seen_guids:
                        new_tweets.append(t)

                if new_tweets:
                    # 按照时间由旧到新依次推送
                    new_tweets.reverse()
                    logger.info(f"🔔 发现博主新发推 {len(new_tweets)} 篇！正在实时推送到微信...")

                    for t in new_tweets:
                        title, content = self.build_message(t, is_startup=False)
                        self.push_to_wechat(title, content)
                        self.seen_guids.add(t["guid"])
                        time.sleep(1)

                if len(self.seen_guids) > 1000:
                    self.seen_guids = set(list(self.seen_guids)[-500:])

            except KeyboardInterrupt:
                logger.info("🛑 监控程序已手动退出。")
                break
            except Exception as e:
                logger.error(f"轮询异常: {e}", exc_info=True)
                time.sleep(5)


if __name__ == "__main__":
    try:
        monitor = TwitterMonitor()
        monitor.run()
    except Exception as e:
        logger.critical(f"程序异常崩溃: {e}", exc_info=True)
        time.sleep(10)
