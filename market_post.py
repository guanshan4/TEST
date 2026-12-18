import argparse
import datetime as dt
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

import pandas_market_calendars as calendars
import requests
from requests_oauthlib import OAuth1

JST = ZoneInfo("Asia/Tokyo")
NEW_YORK = ZoneInfo("America/New_York")
SYMBOLS = ("SPY", "QQQ", "DIA")
STATE = Path(".market-post-state.json")
CNBC_SEARCH = {
    "q": 'site:cnbc.com (stocks OR "stock market" OR "Wall Street" OR "S&P 500" OR "Federal Reserve") when:3d',
    "hl": "en-US",
    "gl": "US",
    "ceid": "US:en",
}
NEWS_FEEDS = (
    ("CNBC", "https://news.google.com/rss/search", CNBC_SEARCH, {"news.google.com"}),
    ("WSJ", "https://feeds.a.dj.com/rss/RSSMarketsMain.xml", None, {"wsj.com", "www.wsj.com"}),
)
TOPICS = (
    ("米株全体", r"\b(?:s&p\s*500|dow jones|nasdaq composite|stock market|wall street closes)\b"),
    ("金利・FRB", r"\b(?:fomc|treasury yields?|rate cuts?|rate hikes?|interest rates?|(?:fed|federal reserve) (?:chair|minutes|meeting|decision|policy|officials))\b"),
    ("米経済指標", r"\b(?:inflation|consumer prices|jobs report|payrolls|retail sales|gdp|pce|cpi)\b"),
    ("企業決算", r"\b(?:earnings|quarterly results|revenue|profit outlook|guidance)\b"),
    ("セクター・個別株", r"\b(?:stocks?|shares?|nasdaq|wall street|equities)\b"),
)
OPINION = re.compile(r"\b(?:jim cramer|top picks|analyst calls|stocks to buy|should you buy)\b", re.I)
OTHER_ASSETS = re.compile(r"^(?:gold|silver|copper|oil|crude|bitcoin|crypto|ether)\b", re.I)
EQUITIES = re.compile(r"\b(?:stocks?|shares?|equities|s&p\s*500|nasdaq|dow jones)\b", re.I)


def market_dates(now):
    day = now.astimezone(JST).date() - dt.timedelta(days=1)
    calendar = calendars.get_calendar("NYSE")
    schedule = calendar.schedule(day - dt.timedelta(days=16), day + dt.timedelta(days=16))
    dated = schedule[schedule.index.date <= day]
    if dated.iloc[-1]["market_close"].to_pydatetime() + dt.timedelta(minutes=20) > now:
        raise RuntimeError("対象日の引けから20分後に実行してください")
    completed = dated
    previous, latest = (session.date() for session in completed.index[-2:])
    future = schedule[schedule.index.date > day]
    return day, previous, latest, future.index[0].date()


def get_changes(previous, latest):
    response = requests.get(
        "https://data.alpaca.markets/v2/stocks/bars",
        headers={
            "APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"],
            "APCA-API-SECRET-KEY": os.environ["ALPACA_API_SECRET"],
        },
        params={
            "symbols": ",".join(SYMBOLS),
            "timeframe": "1Day",
            "start": dt.datetime.combine(previous, dt.time(), NEW_YORK).isoformat(),
            "end": dt.datetime.combine(latest, dt.time(16), NEW_YORK).isoformat(),
            "feed": "sip",
            "adjustment": "all",
        },
        timeout=20,
    )
    if response.status_code != 200:
        raise RuntimeError(f"Alpaca API HTTP {response.status_code}")
    bars = response.json()["bars"]
    changes = {}
    for symbol in SYMBOLS:
        closes = {
            dt.datetime.fromisoformat(bar["t"]).astimezone(NEW_YORK).date(): float(bar["c"])
            for bar in bars.get(symbol, [])
        }
        prices = [closes.get(date) for date in (previous, latest)]
        if any(price is None or not math.isfinite(price) or price <= 0 for price in prices):
            raise RuntimeError(f"{symbol}の必要な終値が取得できませんでした")
        before, after = prices
        change = round((after / before - 1) * 100, 2)
        changes[symbol] = change or 0.0
    return changes


def get_headlines(now, closed):
    cutoff = now - dt.timedelta(hours=72 if closed else 36)
    candidates = []
    for priority, (publisher, url, query, hosts) in enumerate(NEWS_FEEDS):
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
                link = item.findtext("link", "").strip()
                target = urlsplit(link)
            except (ValueError, OverflowError):
                continue
            if (timestamp.tzinfo is None or not cutoff <= timestamp <= now
                    or target.scheme != "https" or target.netloc not in hosts):
                continue
            title = " ".join(item.findtext("title", "").removesuffix(" - CNBC").split())
            if not title or OPINION.search(title) or re.search(r"https?://|[@＠]", title, re.I):
                continue
            if OTHER_ASSETS.search(title) and not EQUITIES.search(title):
                continue
            for rank, (topic, pattern) in enumerate(TOPICS):
                if re.search(pattern, title, re.I):
                    candidates.append((priority, rank, -timestamp.timestamp(), topic, publisher, title, link))
                    break

    selected = {}
    for _, _, _, topic, publisher, title, link in sorted(candidates):
        if topic not in selected:
            selected[topic] = (topic, publisher, title, link)
        if len(selected) == 2:
            break
    return list(selected.values())


def text_weight(value):
    # X counts published links separately and weighs most CJK characters as two.
    return sum(1 if ord(character) <= 0x10FF else 2 for character in value)


def shorten(value, budget):
    if text_weight(value) <= budget:
        return value
    prefix = ""
    remaining = budget - text_weight("…")
    for character in value:
        remaining -= text_weight(character)
        if remaining < 0:
            break
        prefix += character
    if " " in prefix:
        prefix = prefix.rsplit(" ", 1)[0]
    return prefix.rstrip() + "…"


def render(now, day, latest, next_session, changes, headlines):
    today = now.astimezone(JST).date()
    heading = f"【米国株｜{today:%m/%d} JST】"
    if day != latest:
        heading += f" 休場・次回 米{next_session:%m/%d}"
    returns = " ".join(f"{symbol} {change:+.2f}%" for symbol, change in changes.items())
    closing = f"米{latest:%m/%d} ETF調整後騰落 {returns}（Alpaca）"
    if not headlines:
        return f"{heading}\n{closing}"

    labels = [f"{topic}｜{publisher} " for topic, publisher, _, _ in headlines]
    weight = text_weight(heading) + text_weight(closing)
    weight += sum(text_weight(label) + 23 + 2 for label in labels) + 1
    title_budget = (280 - weight) // len(headlines)
    if title_budget < 24 and len(headlines) > 1:
        return render(now, day, latest, next_session, changes, headlines[:1])
    news = [
        f"{label}{shorten(title, title_budget)}\n{link}"
        for label, (_, _, title, link) in zip(labels, headlines)
    ]
    return "\n".join([heading, *news, closing])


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
    day, previous, latest, next_session = market_dates(now)
    headlines = get_headlines(now, closed=day != latest)
    content = render(now, day, latest, next_session, get_changes(previous, latest), headlines)
    if args.publish:
        publish(content, today.isoformat(), os.environ["MARKET_POST_BRANCH"])
    else:
        print(content)


if __name__ == "__main__":
    main()
