import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo

import pandas_market_calendars as calendars
import requests
from requests_oauthlib import OAuth1

JST = ZoneInfo("Asia/Tokyo")
NEW_YORK = ZoneInfo("America/New_York")
SYMBOLS = ("SPY", "QQQ", "DIA")
STATE = Path(".market-post-state.json")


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


def render(now, day, latest, next_session, changes):
    today = now.astimezone(JST).date()
    heading = f"【米国株｜{today:%m/%d} JST】"
    returns = "  ".join(f"{symbol} {change:+.2f}%" for symbol, change in changes.items())
    if day != latest:
        note = f"米{day:%m/%d}は休場。次回は米{next_session:%m/%d}。"
    elif all(change > 0 for change in changes.values()):
        note = "主要3ETFがそろって上昇。"
    elif all(change < 0 for change in changes.values()):
        note = "主要3ETFがそろって下落。"
    else:
        note = "主要3ETFの動きはまちまち。"
        if all(change == 0 for change in changes.values()):
            note = "主要3ETFはいずれも小数第2位で横ばい。"
    return f"{heading} {note}\n米{latest:%m/%d}終値ベース {returns}\nETFの調整後騰落率｜Alpaca SIP"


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
    content = render(now, day, latest, next_session, get_changes(previous, latest))
    if args.publish:
        publish(content, today.isoformat(), os.environ["MARKET_POST_BRANCH"])
    else:
        print(content)


if __name__ == "__main__":
    main()
