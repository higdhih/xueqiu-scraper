"""
雪球用户帖子采集工具 - 采集指定用户的所有帖子（含文字和图片），存入 SQLite。

用法：
    1. 复制 .env.example 为 .env，填入 Cookie 和目标用户 ID
    2. pip install -r requirements.txt
    3. python scrape.py

断点续传：脚本中断后重新运行会自动从上次的页码继续。
"""

import os
import re
import json
import time
import sqlite3
import hashlib
from pathlib import Path
from datetime import datetime
from typing import Optional

import requests
from dotenv import load_dotenv

load_dotenv()

# ── 配置 ──────────────────────────────────────────────────────────

COOKIE = os.getenv("XUEQIU_COOKIE", "")
USER_ID = int(os.getenv("XUEQIU_USER_ID", "0"))
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "1.5"))
POST_TYPE = int(os.getenv("TYPE", "0"))  # 0=全部, 1=仅原创
BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "xueqiu_posts.db"
IMAGE_ROOT = BASE_DIR / "images" / str(USER_ID)
MAX_RETRIES = 3

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Cookie": COOKIE,
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://xueqiu.com/",
}

API_URL = "https://xueqiu.com/v4/statuses/user_timeline.json"


# ── 数据库 ─────────────────────────────────────────────────────────

def init_db():
    db = sqlite3.connect(str(DB_PATH))
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS posts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            post_id         INTEGER UNIQUE NOT NULL,
            user_id         INTEGER NOT NULL,
            title           TEXT,
            description     TEXT,
            text_html       TEXT,
            column_full_text TEXT,
            created_at      INTEGER NOT NULL,
            created_str     TEXT NOT NULL,
            target_url      TEXT,
            is_retweet      INTEGER DEFAULT 0,
            retweet_text    TEXT,
            retweet_description TEXT,
            retweet_user_id INTEGER,
            retweet_user_name TEXT,
            image_urls      TEXT,
            local_images    TEXT,
            reply_count     INTEGER DEFAULT 0,
            retweet_count   INTEGER DEFAULT 0,
            like_count      INTEGER DEFAULT 0,
            raw_json        TEXT,
            scraped_at      TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS scrape_progress (
            user_id     INTEGER PRIMARY KEY,
            last_page   INTEGER DEFAULT 0,
            max_page    INTEGER,
            total_posts INTEGER DEFAULT 0,
            updated_at  TEXT DEFAULT (datetime('now'))
        );

        CREATE INDEX IF NOT EXISTS idx_posts_created
            ON posts(created_at DESC);

        CREATE INDEX IF NOT EXISTS idx_posts_retweet
            ON posts(is_retweet);
    """)
    db.commit()
    return db


def get_progress(db):
    row = db.execute(
        "SELECT last_page, max_page FROM scrape_progress WHERE user_id=?",
        (USER_ID,),
    ).fetchone()
    if row:
        return row[0], row[1]
    return 0, None


def save_progress(db, page, max_page=None):
    db.execute(
        """INSERT INTO scrape_progress (user_id, last_page, max_page, updated_at)
           VALUES (?, ?, ?, datetime('now'))
           ON CONFLICT(user_id) DO UPDATE SET
               last_page=excluded.last_page,
               max_page=COALESCE(excluded.max_page, scrape_progress.max_page),
               updated_at=datetime('now')""",
        (USER_ID, page, max_page),
    )
    db.commit()


# ── 图片处理 ──────────────────────────────────────────────────────

def extract_image_urls(text_html: str) -> list[str]:
    """从帖子的 HTML 文本中提取所有图片 URL。"""
    urls = re.findall(r'<img[^>]+src="([^"]+)"', text_html or "")
    # 有些图片 URL 可能是协议相对路径
    result = []
    for u in urls:
        if u.startswith("//"):
            u = "https:" + u
        if u.startswith("http"):
            result.append(u)
    return result


def download_images(post_id: int, image_urls: list[str], headers: dict) -> list[str]:
    """下载帖子关联的图片，返回本地路径列表。"""
    if not image_urls:
        return []

    post_img_dir = IMAGE_ROOT / str(post_id)
    post_img_dir.mkdir(parents=True, exist_ok=True)

    saved = []
    for i, url in enumerate(image_urls):
        # 从 URL 推断扩展名
        ext = ".jpg"
        for known in (".png", ".gif", ".webp", ".jpeg", ".jpg"):
            if known in url.lower():
                ext = known
                break

        fname = f"{i + 1:03d}{ext}"
        fpath = post_img_dir / fname

        if fpath.exists():
            saved.append(str(fpath.relative_to(BASE_DIR)))
            continue

        for attempt in range(MAX_RETRIES):
            try:
                resp = requests.get(url, headers=headers, timeout=30)
                resp.raise_for_status()
                fpath.write_bytes(resp.content)
                saved.append(str(fpath.relative_to(BASE_DIR)))
                break
            except Exception as e:
                if attempt == MAX_RETRIES - 1:
                    print(f"    ⚠ 图片下载失败 [{post_id}] img {i + 1}: {e}")
                else:
                    time.sleep(2 ** attempt)

    return saved


# ── 帖子保存 ──────────────────────────────────────────────────────

def save_post(db, status: dict) -> bool:
    """保存单条帖子到数据库，返回 True 表示新插入（非重复）。"""
    post_id = status["id"]
    text_html = status.get("text", "")
    title = status.get("title", "")
    description = status.get("description", "")
    created_at_ms = status.get("created_at", 0)
    created_str = datetime.fromtimestamp(
        created_at_ms / 1000
    ).strftime("%Y-%m-%d %H:%M:%S") if created_at_ms else ""
    target = status.get("target", "")

    # 转发帖
    retweeted = status.get("retweeted_status")
    is_retweet = 1 if retweeted else 0
    retweet_text = retweeted.get("text") if retweeted else None
    retweet_desc = retweeted.get("description") if retweeted else None
    retweet_user_id = retweeted.get("user_id") if retweeted else None
    retweet_user_name = (
        retweeted.get("user", {}).get("screen_name") if retweeted else None
    )

    # 图片
    image_urls = extract_image_urls(text_html)
    # 如果 text_html 里没有图片，检查 pic 字段
    pic = status.get("pic")
    if pic and isinstance(pic, str) and pic.startswith("http"):
        if pic not in image_urls:
            image_urls.append(pic)

    local_imgs = download_images(post_id, image_urls, HEADERS)

    existing = db.execute(
        "SELECT id FROM posts WHERE post_id=?", (post_id,)
    ).fetchone()
    if existing:
        return False  # 已存在，跳过

    db.execute(
        """INSERT INTO posts (
               post_id, user_id, title, description, text_html,
               column_full_text,
               created_at, created_str, target_url,
               is_retweet, retweet_text, retweet_description,
               retweet_user_id, retweet_user_name,
               image_urls, local_images,
               reply_count, retweet_count, like_count,
               raw_json
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            post_id, USER_ID, title, description, text_html,
            None,
            created_at_ms, created_str, target,
            is_retweet, retweet_text, retweet_desc,
            retweet_user_id, retweet_user_name,
            json.dumps(image_urls, ensure_ascii=False) if image_urls else None,
            json.dumps(local_imgs, ensure_ascii=False) if local_imgs else None,
            status.get("reply_count", 0),
            status.get("retweet_count", 0),
            status.get("like_count", 0),
            json.dumps(status, ensure_ascii=False),
        ),
    )
    return True


# ── 翻页抓取 ──────────────────────────────────────────────────────

def fetch_page(page: int) -> Optional[dict]:
    """获取某一页的帖子列表，返回 JSON 数据或 None。"""
    params = {
        "user_id": USER_ID,
        "page": page,
        "type": POST_TYPE,
        "_": int(time.time() * 1000),
    }
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.get(
                API_URL, params=params, headers=HEADERS, timeout=30
            )
            resp.raise_for_status()
            data = resp.json()

            # 检测登录态失效
            if "statuses" not in data:
                print(f"\n⚠ API 返回异常: {data.get('message', data)}")
                print("  可能是 Cookie 过期，请重新从浏览器获取。")
                return None

            return data
        except requests.exceptions.RequestException as e:
            if attempt < MAX_RETRIES - 1:
                wait = 2 ** attempt * 2
                print(f"  请求失败，{wait}s 后重试 ({attempt + 1}/{MAX_RETRIES})...")
                time.sleep(wait)
            else:
                print(f"\n✗ 第 {page} 页请求失败: {e}")
                return None


def scrape():
    """主抓取流程。"""
    if not COOKIE or COOKIE.startswith("xxx"):
        print("✗ 请先在 .env 文件中设置 XUEQIU_COOKIE")
        return
    if USER_ID == 0:
        print("✗ 请先在 .env 文件中设置 XUEQIU_USER_ID")
        return

    db = init_db()
    last_page, max_page = get_progress(db)

    print(f"目标用户 ID: {USER_ID}")
    print(f"帖子类型: {'仅原创' if POST_TYPE == 1 else '全部（含转发）'}")
    print(f"中断续传起点: 第 {last_page + 1} 页")
    print("─" * 50)

    page = last_page + 1
    new_count = 0
    skip_count = 0

    while True:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] 正在抓取第 {page} 页...", end=" ")

        data = fetch_page(page)
        if data is None:
            print("跳过，继续下一页")
            page += 1
            time.sleep(REQUEST_DELAY)
            continue

        statuses = data.get("statuses", [])
        if not statuses:
            print("无更多帖子。")
            break

        # 获取最大页码
        server_max = data.get("maxPage", 0)
        if server_max:
            max_page = server_max

        page_new = 0
        for status in statuses:
            is_new = save_post(db, status)
            if is_new:
                page_new += 1
                new_count += 1
            else:
                skip_count += 1

        db.commit()
        save_progress(db, page, max_page)

        print(f"本页新增 {page_new} 条，累计新增 {new_count} 条")
        print(f"  (本页共 {len(statuses)} 条，已存在 {len(statuses) - page_new} 条)")

        # 如果已到达最后一页
        if max_page and page >= max_page:
            print(f"\n✓ 已抓取完所有 {max_page} 页")
            break

        page += 1
        time.sleep(REQUEST_DELAY)

    print("─" * 50)
    total = db.execute("SELECT COUNT(*) FROM posts WHERE user_id=?", (USER_ID,)).fetchone()[0]
    print(f"完成！数据库中共 {total} 条帖子（本次新增 {new_count} 条）")
    print(f"数据库: {DB_PATH.resolve()}")
    print(f"图片目录: {IMAGE_ROOT.resolve()}")

    # 显示最后一条帖子的时间，帮助确认进度
    last = db.execute(
        "SELECT created_str, description FROM posts WHERE user_id=? ORDER BY created_at DESC LIMIT 1",
        (USER_ID,),
    ).fetchone()
    if last:
        desc_preview = (last[1] or "")[:60]
        print(f"最新帖子: [{last[0]}] {desc_preview}...")

    db.close()


# ── 导出为 JSONL（方便后续喂给大模型筛选） ──────────────────────────

def export_jsonl():
    """导出所有帖子为 JSONL 格式，方便大模型批量处理。"""
    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    rows = db.execute(
        """SELECT post_id, title, description, text_html, column_full_text,
                  created_str, target_url,
                  is_retweet, retweet_description, retweet_user_name
           FROM posts WHERE user_id=?
           ORDER BY created_at DESC""",
        (USER_ID,),
    ).fetchall()

    out_path = BASE_DIR / f"posts_{USER_ID}.jsonl"
    with open(out_path, "w", encoding="utf-8") as f:
        for r in rows:
            record = dict(r)
            record["text_html"] = record["text_html"] or ""
            # 专栏优先用完整正文，否则用 description
            base_text = record.pop("column_full_text", None) or record["description"] or ""
            # 合并转发原文
            if record["is_retweet"] and record["retweet_description"]:
                record["full_text"] = (
                    base_text
                    + "\n[转发 @" + (record["retweet_user_name"] or "?") + "]: "
                    + record["retweet_description"]
                )
            else:
                record["full_text"] = base_text
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    print(f"✓ 已导出 {len(rows)} 条帖子到: {out_path.resolve()}")
    db.close()


# ── CLI ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="雪球用户帖子采集工具")
    parser.add_argument(
        "action",
        nargs="?",
        default="scrape",
        choices=["scrape", "export"],
        help="scrape: 抓取帖子 | export: 导出为 JSONL（默认: scrape）",
    )
    parser.add_argument(
        "--user-id",
        type=int,
        default=None,
        help="目标用户 ID，不指定则使用 .env 中的 XUEQIU_USER_ID",
    )
    args = parser.parse_args()

    if args.user_id is not None:
        USER_ID = args.user_id
        IMAGE_ROOT = BASE_DIR / "images" / str(USER_ID)

    IMAGE_ROOT.mkdir(parents=True, exist_ok=True)

    if args.action == "scrape":
        scrape()
    elif args.action == "export":
        export_jsonl()
