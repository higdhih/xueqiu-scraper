"""专栏正文补全工具 - 为已抓取的专栏帖子补全完整正文。

从专栏独立页面提取 SNOWMAN_STATUS.text，写入 column_full_text 字段。
断点续传：只处理 column_full_text IS NULL 的记录。
"""

import os
import re
import json
import time
import sqlite3
from pathlib import Path
from datetime import datetime

import requests
from dotenv import load_dotenv

load_dotenv()

COOKIE = os.getenv("XUEQIU_COOKIE", "")
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "1.5"))
BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "xueqiu_posts.db"
MAX_RETRIES = 3

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Cookie": COOKIE,
    "Accept": "text/html,application/xhtml+xml",
    "Referer": "https://xueqiu.com/",
}


def fetch_column_text(post_id: int, user_id: int) -> str | None:
    """从专栏页面提取完整正文 HTML。"""
    url = f"https://xueqiu.com/{user_id}/{post_id}"
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=30)
            resp.raise_for_status()
            match = re.search(
                r"window\.SNOWMAN_STATUS\s*=\s*(\{.+?\});", resp.text, re.DOTALL
            )
            if match:
                status = json.loads(match.group(1))
                text = status.get("text", "")
                if text:
                    return text
            return None
        except Exception as e:
            if attempt < MAX_RETRIES - 1:
                time.sleep(2 ** attempt * 2)
            else:
                print(f"  ✗ 获取失败 post_id={post_id}: {e}")
                return None


def main():
    if not COOKIE or COOKIE.startswith("xxx"):
        print("✗ 请先在 .env 文件中设置 XUEQIU_COOKIE")
        return

    db = sqlite3.connect(str(DB_PATH))

    # 查询待补全的专栏（按用户分组统计）
    pending = db.execute(
        """SELECT p.post_id, p.user_id, p.title
           FROM posts p
           WHERE p.is_column = 1 AND p.column_full_text IS NULL
           ORDER BY p.created_at DESC"""
    ).fetchall()

    if not pending:
        print("✓ 没有需要补全的专栏")
        db.close()
        return

    # 按用户统计
    from collections import Counter
    by_user = Counter(u for _, u, _ in pending)
    print(f"待补全专栏: {len(pending)} 篇")
    for uid, cnt in by_user.items():
        print(f"  用户 {uid}: {cnt} 篇")
    print("─" * 50)

    updated = 0
    skipped = 0
    for i, (post_id, user_id, title) in enumerate(pending):
        title_preview = (title or "无标题")[:40]
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] "
            f"({i + 1}/{len(pending)}) [{user_id}] {title_preview}...",
            end=" ",
            flush=True,
        )

        full_text = fetch_column_text(post_id, user_id)
        if full_text:
            db.execute(
                "UPDATE posts SET column_full_text = ? WHERE post_id = ?",
                (full_text, post_id),
            )
            db.commit()
            updated += 1
            print(f"✓ ({len(full_text)} 字)")
        else:
            skipped += 1
            print("— 无正文或获取失败")

        time.sleep(REQUEST_DELAY)

    print("─" * 50)
    print(f"完成！补全 {updated} 篇，跳过 {skipped} 篇")
    db.close()


if __name__ == "__main__":
    main()
