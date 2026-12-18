import argparse
import datetime as dt
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
import subprocess
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import requests
from requests_oauthlib import OAuth1

JST = ZoneInfo("Asia/Tokyo")
NEW_YORK = ZoneInfo("America/New_York")
STATE = Path(".market-post-state.json")
CNBC_SEARCH = {
    "q": 'site:cnbc.com (stocks OR "stock market" OR "Wall Street" OR "S&P 500" OR "Federal Reserve") when:3d',
    "hl": "en-US",
    "gl": "US",
    "ceid": "US:en",
}
NEWS_FEEDS = (
    ("CNBC", "https://news.google.com/rss/search", CNBC_SEARCH),
    ("WSJ", "https://feeds.a.dj.com/rss/RSSMarketsMain.xml", None),
)
MARKET_SUBJECTS = {
    "s&p 500": "S&P 500",
    "dow": "ダウ",
    "dow jones": "ダウ",
    "nasdaq": "ナスダック",
    "nasdaq composite": "ナスダック総合",
    "u.s. stocks": "米国株",
    "us stocks": "米国株",
    "wall street": "米国株",
    "stocks": "米国株",
}
MARKET_MOVE = re.compile(
    r"(?:(?P<index>\bs&p\s+500|\bdow(?: jones)?|\bnasdaq(?: composite)?|"
    r"\bu\.?s\.? stocks|\bwall street)|(?:^|\bas\s+)(?P<broad>stocks))"
    r"\s+(?:(?:close|end|finish|trade)(?:s|d)?\s+)?"
    r"(?P<move>ris(?:e|es|ing)|rose|gain(?:s|ed)?|climb(?:s|ed)?|jump(?:s|ed)?|"
    r"rall(?:y|ies|ied)|higher|recover(?:s|ed)?|rebound(?:s|ed)?|recoup(?:s|ed)?|"
    r"fall(?:s|ing)?|fell|drop(?:s|ped)?|declin(?:e|es|ed)|slid(?:e|es)?|"
    r"sink(?:s)?|sank|slump(?:s|ed)?|tumble(?:s|d)?|lower|"
    r"flat|mixed|little changed|(?:little|largely) unchanged)\b(?!\s+short\b)",
    re.I,
)
TREASURY_MOVE = re.compile(
    r"\btreasury yields?\s+(?P<move>ris(?:e|es)|rose|climb(?:s|ed)?|"
    r"edge(?:s|d)? higher|fall(?:s)?|fell|slip(?:s|ped)?|drop(?:s|ped)?|"
    r"edge(?:s|d)? lower)\b",
    re.I,
)
TOPIC_COMMENTS = (
    (r"\b(?:fomc|federal reserve|fed|rate cuts?|rate hikes?|interest rates?)\b",
     "次は、FRBの政策見通しと米金利に敏感なハイテク株の反応に注目です。"),
    (r"\b(?:inflation|consumer prices|jobs report|payrolls|retail sales|gdp|pce|cpi)\b",
     "次は、経済指標が米金利の見通しをどう変え、株価にどう波及するかが焦点です。"),
    (r"\b(?:earnings|quarterly results|revenue|profit outlook|guidance)\b",
     "決算関連では、各社の業績見通しが同業の株価にも波及するかが焦点です。"),
    (r"\b(?:tech|chip|semiconductor|ai)\b",
     "ハイテク株の値動きが、ほかのセクターにも広がるかが焦点です。"),
)
OPINION = re.compile(r"\b(?:jim cramer|top picks|analyst calls|stocks to buy|should you buy)\b", re.I)


def movement_phrase(verb):
    if verb.startswith(("recover", "rebound", "recoup")):
        return "持ち直しました"
    if verb == "mixed":
        return "まちまちでした"
    if verb == "flat" or "changed" in verb:
        return "ほぼ横ばいでした"
    if verb.startswith(("fall", "fell", "drop", "declin", "slid", "sink", "sank", "slump", "tumble", "slip")) or "lower" in verb:
        return "下落しました"
    return "上昇しました"


def parse_market_movement(title):
    # Futures, forecasts, and global markets do not establish a U.S. cash equity move.
    if OPINION.search(title) or re.search(
        r"\b(?:futures|premarket|pre-market|stock futures|stocks to watch|stocks could|"
        r"stocks may|stocks set to|global stocks|european stocks|asian stocks|"
        r"china stocks|japanese stocks|indian stocks)\b", title, re.I
    ):
        return None
    match = MARKET_MOVE.search(title)
    if not match:
        return None
    subject = " ".join((match["index"] or match["broad"]).lower().split())
    subject = MARKET_SUBJECTS.get(subject, "米国株")
    direction = movement_phrase(match["move"].lower())
    if subject != "米国株" and direction == "まちまちでした":
        return None
    return subject, direction


def get_market_report(now):
    cutoff = now - dt.timedelta(hours=72)
    recent = now - dt.timedelta(hours=36)
    candidates = []
    for priority, (publisher, url, query) in enumerate(NEWS_FEEDS):
        try:
            response = requests.get(url, params=query, timeout=8)
            response.raise_for_status()
            items = ET.fromstring(response.content).findall("./channel/item")
        except (requests.RequestException, ET.ParseError):
            print(f"{publisher}の見出しフィードを取得できませんでした", flush=True)
            continue
        for item in items:
            if publisher == "CNBC" and item.findtext("source") != "CNBC":
                continue
            try:
                timestamp = parsedate_to_datetime(item.findtext("pubDate", ""))
            except (ValueError, OverflowError):
                continue
            if timestamp.tzinfo is None or not cutoff <= timestamp <= now:
                continue
            title = " ".join(item.findtext("title", "").removesuffix(" - CNBC").split())
            movement = parse_market_movement(title)
            if movement:
                has_context = TREASURY_MOVE.search(title) or any(
                    re.search(pattern, title, re.I) for pattern, _ in TOPIC_COMMENTS
                )
                candidates.append((timestamp < recent, priority, not has_context,
                                   -timestamp.timestamp(), timestamp, publisher, title, movement))

    if not candidates:
        return None
    _, _, _, _, timestamp, publisher, title, movement = min(candidates)
    return timestamp, publisher, title, movement


def render(today, report):
    timestamp, publisher, title, (subject, direction) = report
    market = f"{subject}は{direction}。"
    treasury = TREASURY_MOVE.search(title)
    if treasury:
        yield_move = movement_phrase(treasury["move"].lower())
        detail = f"米国債利回りは{yield_move}。金利に敏感なハイテク株の反応が次の焦点です。"
    else:
        detail = next(
            (comment for pattern, comment in TOPIC_COMMENTS if re.search(pattern, title, re.I)),
            "次は、この動きが他の主要指数やセクターにも広がるかに注目です。",
        )
    publication = timestamp.astimezone(NEW_YORK)
    return f"【米国株｜{today:%m/%d} JST】\n{market}{detail}\n出典 {publisher}（米{publication:%m/%d}報道）"


def save_state(state, branch):
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", str(STATE)], check=True)
    subprocess.run(["git", "commit", "-m", f"Record X post {state['date']} ({state['status']})"], check=True)
    subprocess.run(["git", "push", "origin", f"HEAD:refs/heads/{branch}"], check=True)


def publish(content, today, branch):
    if STATE.exists():
        prior = json.loads(STATE.read_text(encoding="utf-8"))
        if prior["date"] >= today:
            if prior["status"] == "pending":
                raise RuntimeError("投稿結果をXで確認してください。同日の再送は停止しました")
            print("投稿済みです")
            return
    auth = OAuth1(
        os.environ["X_API_KEY"], os.environ["X_API_SECRET"],
        os.environ["X_ACCESS_TOKEN"], os.environ["X_ACCESS_TOKEN_SECRET"],
    )
    save_state({"date": today, "status": "pending"}, branch)
    response = requests.post(
        "https://api.x.com/2/tweets", auth=auth, json={"text": content}, timeout=20,
    )
    if response.status_code != 201:
        raise RuntimeError(f"X API HTTP {response.status_code}。同日の再送前に投稿結果を確認してください")
    post_id = response.json()["data"]["id"]
    print(f"https://x.com/i/web/status/{post_id}", flush=True)
    save_state({"date": today, "status": "posted", "post_id": post_id}, branch)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    today = now.astimezone(JST).date()
    report = get_market_report(now)
    if not report:
        print("株価の動きを確認できる見出しが見つかりませんでした")
        return
    content = render(today, report)
    if args.publish:
        publish(content, today.isoformat(), os.environ["MARKET_POST_BRANCH"])
    else:
        print(content)


if __name__ == "__main__":
    main()
