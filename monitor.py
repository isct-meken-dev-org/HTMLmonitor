#!/usr/bin/env python3
"""
指定URLのページ本文テキストの変化を検知し、Discordに差分を通知する。

- urls.yml に監視対象を列挙
- 前回のテキストを snapshots/ に保存し、今回取得分と比較
- 変化があれば Discord Webhook (環境変数 DISCORD_WEBHOOK_URL) に差分を投稿

使い方:
  python monitor.py          1回だけチェックして終了
  python monitor.py --loop   INTERVAL_MINUTES(既定10)分ごとにチェックし続ける(常駐用)
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import logging
import logging.handlers
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "urls.yml"
SNAPSHOT_DIR = ROOT / "snapshots"
LOG_DIR = ROOT / "logs"
ENV_PATH = ROOT / ".env"

DISCORD_LIMIT = 2000
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 html-monitor"
)
POST_COUNT_DIFF_RE = re.compile(r"-(\d+) posts\n\+(\d+) posts")

log = logging.getLogger("html-monitor")


@dataclass(frozen=True)
class Target:
    url: str
    name: str
    ignore_patterns: tuple[re.Pattern[str], ...]

    @classmethod
    def from_dict(cls, data: dict) -> Target:
        if "url" not in data:
            raise ValueError(f"url がない監視対象があります: {data}")
        url = str(data["url"])
        name = str(data.get("name") or url)
        patterns = tuple(re.compile(p) for p in (data.get("ignore_patterns") or []))
        return cls(url=url, name=name, ignore_patterns=patterns)


def setup_logging() -> None:
    """logs/monitor.log(5MB×3世代でローテーション)と、あればコンソールに出力する。"""
    if log.handlers:
        return
    LOG_DIR.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    handlers: list[logging.Handler] = [
        logging.handlers.RotatingFileHandler(
            LOG_DIR / "monitor.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
        )
    ]
    if sys.stdout is not None:  # pythonw.exe で起動した場合はコンソールがない
        handlers.append(logging.StreamHandler(sys.stdout))
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)


def load_env() -> None:
    """.env の KEY=VALUE を環境変数に読み込む(既に設定済みの変数は上書きしない)。"""
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config() -> list[Target]:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return [Target.from_dict(t) for t in (data.get("targets") or [])]


def create_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def fetch_html(session: requests.Session, url: str, retries: int = 3) -> str:
    last_err: Exception | None = None
    for i in range(retries):
        try:
            r = session.get(url, timeout=30)
            r.raise_for_status()
            r.encoding = r.apparent_encoding or r.encoding  # 日本語サイトの文字化け対策
            return r.text
        except requests.RequestException as e:
            last_err = e
            if i < retries - 1:  # 最終リトライ後はスリープ不要
                time.sleep(2 * (i + 1))
    raise RuntimeError(f"取得失敗: {url} ({last_err})")


def html_to_text(html: str, ignore_patterns: tuple[re.Pattern[str], ...]) -> str:
    """HTMLから本文テキストを抽出して正規化する。"""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()

    lines: list[str] = []
    for raw_line in soup.get_text(separator="\n").splitlines():
        line = re.sub(r"\s+", " ", raw_line).strip()
        for pat in ignore_patterns:
            line = pat.sub("", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines) + "\n"


def snapshot_path(url: str) -> Path:
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return SNAPSHOT_DIR / f"{key}.txt"


def extract_new_post_count(old: str, new: str) -> int:
    diff_lines = list(
        difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1)
    )[2:]
    diff_text = "\n".join(diff_lines)
    log.debug(diff_text)

    match = POST_COUNT_DIFF_RE.search(diff_text)
    if not match:
        return 0
    before, after = int(match.group(1)), int(match.group(2))
    return after - before


def notify_discord(session: requests.Session, content: str) -> None:
    webhook = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook:
        log.warning("[warn] DISCORD_WEBHOOK_URL 未設定のため通知をスキップ\n%s", content)
        return

    payload = {"content": content[:DISCORD_LIMIT]}
    r = session.post(webhook, json=payload, timeout=30)
    if r.status_code == 429:  # レート制限
        time.sleep(float(r.json().get("retry_after", 2)))
        r = session.post(webhook, json=payload, timeout=30)
    r.raise_for_status()


def check_target(session: requests.Session, target: Target) -> bool:
    """1件チェック。変化があれば True。"""
    text = html_to_text(fetch_html(session, target.url), target.ignore_patterns)
    path = snapshot_path(target.url)

    if not path.exists():
        path.write_text(text, encoding="utf-8")
        log.info("[init] %s: 初回スナップショットを保存", target.name)
        return False

    old = path.read_text(encoding="utf-8")
    if old == text:
        log.info("[same] %s", target.name)
        return False

    diff = extract_new_post_count(old, text)
    if diff > 0:
        notify_discord(session, f"{diff}件の新しいポスト\n{target.url}")
    elif diff < 0:
        notify_discord(session, f"誰かが{-diff}件ツイ消ししたぜ！\n{target.url}")

    path.write_text(text, encoding="utf-8")
    log.info("[diff] %s: new %d posts", target.name, diff)
    return True


def run_once(session: requests.Session) -> None:
    SNAPSHOT_DIR.mkdir(exist_ok=True)
    errors: list[str] = []

    for target in load_config():  # 毎回読み直すので urls.yml の変更は再起動なしで反映される
        try:
            check_target(session, target)
        except Exception as e:  # 1件の失敗で全体を止めない
            log.error("[error] %s: %s", target.name, e)
            errors.append(f"{target.name}: {e}")

    if errors and os.environ.get("NOTIFY_ERRORS", "false").lower() == "true":
        header = "⚠️ **監視エラー**\n"
        notify_discord(session, header + "\n".join(errors)[: DISCORD_LIMIT - len(header)])


def main() -> int:
    parser = argparse.ArgumentParser(description="HTMLの差分を監視してDiscordへ通知")
    parser.add_argument(
        "--loop", action="store_true", help="一定間隔でチェックし続ける"
    )
    args = parser.parse_args()

    load_env()
    setup_logging()

    with create_session() as session:
        if not args.loop:
            run_once(session)
            return 0

        interval = float(os.environ.get("INTERVAL_MINUTES", "10")) * 60
        log.info("[start] %g分間隔で監視を開始", interval / 60)
        while True:
            started = time.monotonic()
            try:
                run_once(session)
            except Exception:  # urls.yml の書き間違いなどでも常駐プロセスは止めない
                log.exception("[error] チェック中に予期しないエラー")
            time.sleep(max(0.0, interval - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.exit(main())
