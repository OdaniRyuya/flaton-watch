"""
オーシャン東九フェリー 空き監視スクリプト
予約サイト（yoyaku-otf.jp）で、指定した日・航路・部屋に空きが出たら LINE に通知します。
大人1名・車両なし（徒歩）の想定です。

環境変数:
  FERRY_DATES                監視する乗船日（YYYYMMDD、複数可）例: 20261225,20261227
  FERRY_ROUTE                航路コード（省略時 12 = 東京→徳島）
                             12=東京→徳島 13=東京→新門司 21=徳島→東京 23=徳島→新門司 31=新門司→東京 32=新門司→徳島
  FERRY_ROOMS                通知する部屋名（カンマ区切り、省略時「二等洋室」）
                             例: 二等洋室,二等洋室(女性部屋)
  LINE_CHANNEL_ACCESS_TOKEN  LINE Messaging API のチャネルアクセストークン
"""

import json
import os
import re
import sys

import requests
from bs4 import BeautifulSoup

BASE = "https://yoyaku-otf.jp"
STATE_FILE = "ferry_state.json"
ROUTE_NAMES = {
    "12": "東京→徳島", "13": "東京→新門司", "21": "徳島→東京",
    "23": "徳島→新門司", "31": "新門司→東京", "32": "新門司→徳島",
}
HEADERS = {
    "User-Agent": "Mozilla/5.0 (personal seat-availability checker; 5-10 min interval)",
    "Accept-Language": "ja",
}


def normalize(name: str) -> str:
    """部屋名から空白と「※〜」の注記を取り除く。例: '二等洋室(女性部屋) ※女性専用' -> '二等洋室(女性部屋)'"""
    name = re.sub(r"\s+", "", name)
    return name.split("※")[0]


def fetch_rooms(date: str, route: str) -> tuple[list[dict], str]:
    """指定日の部屋ごとの空き状況と、出発情報を返す。運航がない日は空リスト。"""
    s = requests.Session()
    s.headers.update(HEADERS)

    # 0. ブラウザと同じく、まず予約サイトのトップページを開く（セッションのCookieを受け取る）
    r0 = s.get(f"{BASE}/ryokyaku", timeout=30)
    if r0.status_code == 403:
        body = BeautifulSoup(r0.text, "html.parser").get_text(" ", strip=True)[:300]
        raise RuntimeError(f"トップページで403 拒否 server={r0.headers.get('Server')} 本文: {body}")
    r0.raise_for_status()

    # 1. トップページの「同意する」→「新規予約へ進む」と同じ操作で検索画面を開く（CSRFトークンを取得）
    r1 = s.get(
        f"{BASE}/ryokyaku/yoyaku/new",
        params={"agree_with": "1", "commit": "新規予約へ進む"},
        headers={"Referer": f"{BASE}/ryokyaku"},
        timeout=30,
    )
    if r1.status_code == 403:
        # 原因の切り分け用：拒否したのが誰か（サーバーの種類）と、拒否ページの文言を出す
        body = BeautifulSoup(r1.text, "html.parser").get_text(" ", strip=True)[:300]
        raise RuntimeError(f"403 拒否 server={r1.headers.get('Server')} 本文: {body}")
    r1.raise_for_status()
    token_input = BeautifulSoup(r1.text, "html.parser").select_one("input[name=authenticity_token]")
    if token_input is None:
        raise RuntimeError("検索画面のトークンが見つかりません（サイトの仕様が変わった可能性）")

    # 2. 片道・航路・日付で検索する
    data = {
        "_method": "patch",
        "authenticity_token": token_input["value"],
        "w_ryokyaku_yoyaku[ohuku_yoyaku_kb]": "2",  # 片道
        "w_ryokyaku_yoyaku[koro_cd]": route,
        "w_ryokyaku_yoyaku[yuki_jyosen_on]": f"{date[:4]}/{date[4:6]}/{date[6:]}",
        "w_ryokyaku_yoyaku[kaeri_jyosen_on]": "",
        "commit": "次へ進む",
    }
    r2 = s.post(
        f"{BASE}/ryokyaku/yoyaku/search",
        data=data,
        headers={"Referer": f"{BASE}/ryokyaku/yoyaku/search", "Origin": BASE},
        timeout=30,
    )
    r2.raise_for_status()
    soup = BeautifulSoup(r2.text, "html.parser")
    text = soup.get_text(" ", strip=True)

    if "運航はございません" in text:
        return [], "運航なし"

    rooms = []
    for tr in soup.select("tr"):
        th = tr.select_one("th.room")
        td = tr.select_one("td.spare_ct")
        if th and td:
            rooms.append({"name": normalize(th.get_text()), "status": td.get_text(strip=True)})

    m = re.search(r"出発\s*(.+?発)", text)
    return rooms, (m.group(1) if m else "")


def send_line(text: str) -> None:
    """ボットを友だち追加している全員に送る（ブロードキャスト）。"""
    token = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
    r = requests.post(
        "https://api.line.me/v2/bot/message/broadcast",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"messages": [{"type": "text", "text": text[:4900]}]},
        timeout=30,
    )
    if r.status_code >= 300:
        print(f"LINE送信失敗: {r.status_code} {r.text}", file=sys.stderr)
        r.raise_for_status()


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def is_available(status: str) -> bool:
    """○・△・残り数字なら空きあり。×や空欄は空きなし。"""
    return bool(status) and status != "×"


def main() -> None:
    dates = re.findall(r"\d{8}", os.environ.get("FERRY_DATES", ""))
    if not dates:
        print("FERRY_DATES が設定されていないため、フェリーの監視はスキップします")
        return
    route = os.environ.get("FERRY_ROUTE", "").strip() or "12"
    wanted = [normalize(x) for x in (os.environ.get("FERRY_ROOMS", "") or "二等洋室").split(",") if x.strip()]
    route_name = ROUTE_NAMES.get(route, route)

    state = load_state()
    for date in dates:
        try:
            rooms, dep = fetch_rooms(date, route)
        except Exception as e:  # 一時的なエラーは次回に再確認
            print(f"{date} {route_name}: 取得失敗 {e}", file=sys.stderr)
            continue

        if not rooms:
            print(f"{date} {route_name}: {dep or '部屋情報が見つかりません（予約受付前・終了の可能性）'}")
            continue

        for room in rooms:
            if room["name"] not in wanted:
                continue
            key = f"{date}|{route}|{room['name']}"
            prev = state.get(key)
            cur = room["status"]
            print(f"{date} {route_name} {room['name']}: {cur}（前回: {prev}）")

            if is_available(cur) and not (prev is not None and is_available(prev)):
                d = f"{int(date[4:6])}/{int(date[6:])}"
                send_line(
                    f"⛴ フェリーに空きが出ました！（{route_name}）\n"
                    f"{d} {dep}\n"
                    f"{room['name']}　空き: {cur}\n\n"
                    f"今すぐ予約👇\n{BASE}/ryokyaku"
                )
                print("→ LINE通知を送信")
            state[key] = cur

    save_state(state)


if __name__ == "__main__":
    main()
