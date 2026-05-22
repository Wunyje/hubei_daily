#!/usr/bin/env python3
"""
湖北日报数字报爬虫 — 将每日报纸内容抓取为 Markdown 文件。

用法:
  python scrape_hubei_daily.py -d 2026-05-21                    # 单期
  python scrape_hubei_daily.py -s 2025-12-01 -e 2026-05-21      # 批量
"""

import argparse
import logging
import os
import re
import time
from datetime import date, timedelta

import requests
from bs4 import BeautifulSoup, Comment

BASE_URL = "https://epaper.hubeidaily.net"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; HubeiDailyScraper/1.0; +https://github.com/user/hubei-daily-scraper)"
}
OUTPUT_DIR_DEFAULT = "hubei_daily"
DELAY_DEFAULT = 1.0
RETRIES = 3
TIMEOUT = 15


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def build_urls(date_str: str) -> dict:
    """给定 YYYY-MM-DD，构造所有 URL 模板。"""
    ymd = date_str.replace("-", "")
    yy_mm = ymd[:6]
    dd = ymd[6:]
    return {
        "issue_index": f"{BASE_URL}/pc/column/{yy_mm}/{dd}/",
        "edition_template": f"{BASE_URL}/pc/column/{yy_mm}/{dd}/node_{{nn}}.html",
        "content_prefix": f"{BASE_URL}/pc/content/{yy_mm}/{dd}/content_",
        "pic_prefix": f"{BASE_URL}/pic/{yy_mm}/{dd}/",
    }


def fetch_page(url: str, session: requests.Session, retries: int = RETRIES) -> str | None:
    """HTTP GET，带指数退避重试，返回文本或 None。"""
    for attempt in range(1, retries + 1):
        try:
            resp = session.get(url, headers=HEADERS, timeout=TIMEOUT)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            # 强制 UTF-8 解码，去除 BOM；服务器 Content-Type 缺 charset，requests 会误判
            text = resp.content.decode("utf-8-sig")
            return text
        except requests.RequestException as e:
            logging.warning("fetch_page 失败 (尝试 %d/%d): %s %s", attempt, retries, url, e)
            if attempt < retries:
                time.sleep(2 ** (attempt - 1))
    return None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def get_editions(issue_index_url: str, session: requests.Session) -> list[dict]:
    """解析期索引页面，返回版面列表 [{number, name, node_url}]。"""
    html = fetch_page(issue_index_url, session)
    if html is None:
        return []

    soup = BeautifulSoup(html, "html.parser")
    editions = []
    for a in soup.find_all("a", href=re.compile(r"^node_\d+\.html$")):
        href = a.get("href", "")
        m = re.search(r"node_(\d+)\.html", href)
        if not m:
            continue
        number = m.group(1)
        # 尝试从 <a> 或其子元素取标题
        title = a.get_text(strip=True)
        if not title:
            title = f"第{number}版"
        editions.append({
            "number": number,
            "name": title,
            "node_url": href if href.startswith("http") else requests.compat.urljoin(issue_index_url, href),
        })
    # 按版面号排序
    editions.sort(key=lambda x: int(x["number"]))
    return editions


def get_articles(edition_url: str, session: requests.Session) -> list[dict]:
    """解析版面页，返回文章列表 [{title, url, content_id}]。"""
    html = fetch_page(edition_url, session)
    if html is None:
        return []

    soup = BeautifulSoup(html, "html.parser")
    articles = []
    seen_urls = set()
    for a in soup.find_all("a", href=re.compile(r"content_\d+\.html")):
        href = a.get("href", "")
        m = re.search(r"content_(\d+)\.html", href)
        if not m:
            continue
        content_id = m.group(1)
        # 取 <a> 内文本，可能是子 <h4> 或直接文本
        title = (a.get_text(strip=True) or "").strip()
        if not title:
            h4 = a.find("h4")
            if h4:
                title = h4.get_text(strip=True)
        if not title:
            continue

        full_url = href if href.startswith("http") else requests.compat.urljoin(edition_url, href)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        articles.append({"title": title, "url": full_url, "content_id": content_id})
    return articles


def parse_article(article_url: str, session: requests.Session) -> dict | None:
    """获取并解析文章页面，返回 {title, paragraphs, images} 或 None。"""
    html = fetch_page(article_url, session)
    if html is None:
        return None

    soup = BeautifulSoup(html, "html.parser")

    # 提取 <!--enpcontent--> 内的内容
    enpcontent = None
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        if "enpcontent" in comment and "/enpcontent" not in comment:
            # 找到开始标记后的兄弟节点直到 /enpcontent
            content_parts = []
            for sibling in comment.next_elements:
                if isinstance(sibling, Comment) and "/enpcontent" in sibling:
                    break
                if isinstance(sibling, str):
                    content_parts.append(str(sibling))
                else:
                    content_parts.append(str(sibling))
            enpcontent = BeautifulSoup(" ".join(content_parts), "html.parser")
            break

    if enpcontent is None:
        return None

    # 标题: 取 enpcontent 内的 <h1>
    title_tag = enpcontent.find("h1")
    title = title_tag.get_text(strip=True) if title_tag else ""

    # 段落
    paragraphs = []
    for p in enpcontent.find_all("p"):
        txt = p.get_text(strip=True)
        if txt:
            paragraphs.append(txt)

    # 图片: enpcontent 内 + 页面中 div.newspaper-pic 内，排除 footer 等装饰图
    images = []
    seen_srcs = set()
    for img in enpcontent.find_all("img") + soup.select("div.newspaper-pic img"):
        src = img.get("src", "")
        if not src or "footer" in src or "resouce" in src:
            continue
        # 相对 → 绝对
        if src.startswith("../../"):
            src = requests.compat.urljoin(article_url, src)
        elif src.startswith("/"):
            src = BASE_URL + src
        if src in seen_srcs:
            continue
        seen_srcs.add(src)
        alt = img.get("alt", "") or ""
        # 图片说明：看 img 之后的兄弟 <p> 或父元素的 <p>
        caption = ""
        sibling = img.next_sibling
        if sibling and sibling.name == "p":
            caption = sibling.get_text(strip=True)
        elif img.parent and img.parent.name == "p":
            cap_p = img.parent.find_next_sibling("p")
            if cap_p:
                caption = cap_p.get_text(strip=True)
        images.append({"src": src, "alt": alt, "caption": caption})

    return {"title": title, "paragraphs": paragraphs, "images": images}


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

def render_markdown(date_str: str, editions: list[dict], output_path: str) -> str:
    """渲染为 Markdown 文件，返回路径。"""
    dt = date.fromisoformat(date_str)
    lines = [f"# 湖北日报 {dt.year}年{dt.month:02d}月{dt.day:02d}日", ""]

    for ed in editions:
        edition_name = ed["name"]
        lines.append(f"## {edition_name}")
        lines.append("")
        for art in ed.get("articles", []):
            lines.append(f"### {art['title']}")
            lines.append("")
            for para in art.get("paragraphs", []):
                lines.append(para)
                lines.append("")
            for img in art.get("images", []):
                caption = img["caption"] or img["alt"] or "图片"
                lines.append(f"![{caption}]({img['src']})")
                lines.append("")

    content = "\n".join(lines).rstrip() + "\n"

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(content)
    logging.info("已写入: %s", output_path)
    return output_path


# ---------------------------------------------------------------------------
# Single-issue & batch
# ---------------------------------------------------------------------------

def scrape_single_issue(date_str: str, output_dir: str = OUTPUT_DIR_DEFAULT,
                        session: requests.Session | None = None,
                        delay: float = DELAY_DEFAULT) -> str | None:
    """爬取单期报纸，返回输出路径，当日无报返回 None。"""
    if session is None:
        session = requests.Session()

    urls = build_urls(date_str)
    logging.info("开始爬取: %s", date_str)

    # 1. 获取版面列表
    editions = get_editions(urls["issue_index"], session)
    if not editions:
        logging.info("跳过 %s: 无版面 (可能当日无报)", date_str)
        return None
    time.sleep(delay)

    # 2. 逐版逐篇
    for ed in editions:
        logging.info("  处理 %s", ed["name"])
        articles = get_articles(ed["node_url"], session)
        time.sleep(delay)

        parsed = []
        for art in articles:
            data = parse_article(art["url"], session)
            time.sleep(delay)
            if data is None:
                logging.warning("  跳过文章 %s: 解析失败", art["title"])
                continue
            data["title"] = art["title"]  # 优先用版面页的标题
            parsed.append(data)
        ed["articles"] = parsed

    # 3. 输出
    ymd = date_str.replace("-", "")
    output_path = os.path.join(output_dir, f"湖北日报_{date_str}.md")
    return render_markdown(date_str, editions, output_path)


def get_date_range(start_date: str, end_date: str) -> list[str]:
    """生成 YYYY-MM-DD 日期列表（含两端）。"""
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    days = []
    current = start
    while current <= end:
        days.append(current.isoformat())
        current += timedelta(days=1)
    return days


def scrape_batch(start_date: str, end_date: str, output_dir: str = OUTPUT_DIR_DEFAULT,
                 delay: float = DELAY_DEFAULT) -> dict:
    """批量爬取日期范围，返回统计。"""
    days = get_date_range(start_date, end_date)
    stats: dict = {"total": len(days), "success": 0, "skipped": 0, "failed": 0, "errors": []}

    session = requests.Session()
    for i, ds in enumerate(days, 1):
        logging.info("[%d/%d] %s", i, len(days), ds)
        try:
            result = scrape_single_issue(ds, output_dir, session, delay)
            if result is None:
                stats["skipped"] += 1
            else:
                stats["success"] += 1
        except Exception as e:
            logging.error("失败 %s: %s", ds, e)
            stats["failed"] += 1
            stats["errors"].append({"date": ds, "error": str(e)})

    session.close()
    return stats


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="湖北日报数字报爬虫")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("-d", "--date", help="单期日期 YYYY-MM-DD")
    group.add_argument("-s", "--start", help="批量开始日期 YYYY-MM-DD")
    parser.add_argument("-e", "--end", help="批量结束日期 (默认今天)")
    parser.add_argument("-o", "--output", default=OUTPUT_DIR_DEFAULT, help="输出目录")
    parser.add_argument("-w", "--delay", type=float, default=DELAY_DEFAULT, help="请求间隔秒数")
    parser.add_argument("-l", "--log", help="日志文件路径")
    args = parser.parse_args()

    # 日志
    log_level = logging.INFO
    log_kwargs = {"level": log_level, "format": "%(asctime)s %(levelname)s %(message)s"}
    if args.log:
        log_kwargs["filename"] = args.log
    logging.basicConfig(**log_kwargs)

    if args.date:
        result = scrape_single_issue(args.date, args.output, delay=args.delay)
        if result is None:
            print(f"{args.date}: 当日无报")
        else:
            print(f"完成: {result}")
    else:
        end = args.end or date.today().isoformat()
        stats = scrape_batch(args.start, end, args.output, args.delay)
        print(
            f"批量完成: 总计 {stats['total']} 天, "
            f"成功 {stats['success']}, "
            f"跳过 {stats['skipped']}, "
            f"失败 {stats['failed']}"
        )
        if stats["errors"]:
            for err in stats["errors"]:
                print(f"  {err['date']}: {err['error']}")


if __name__ == "__main__":
    main()
