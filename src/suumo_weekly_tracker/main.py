import argparse
import json
import logging
import math
import os
import random
import re
import ssl
import time
import unicodedata
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv

from .sheets import sync_with_spreadsheet
from .state import run_lock, write_json

load_dotenv()

SUUMO_SEARCH_URL = os.getenv("SUUMO_SEARCH_URL")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID")
GOOGLE_CREDENTIALS_PATH = os.getenv("GOOGLE_CREDENTIALS_PATH", "service_account.json")
SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL")
SUUMO_DATA_DIR = Path(os.getenv("SUUMO_DATA_DIR") or ".suumo-data")

try:
    PACKAGE_VERSION = version("suumo-weekly-tracker")
except PackageNotFoundError:
    PACKAGE_VERSION = "0.1.0"

HEADERS = {
    "User-Agent": (
        f"suumo-weekly-tracker/{PACKAGE_VERSION} "
        "(+https://github.com/sampe-bot/suumo-weekly-tracker)"
    ),
    "Accept-Language": "ja-JP,ja;q=0.9",
}

logger = logging.getLogger(__name__)

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 502, 503, 504})
RETRYABLE_REQUEST_ERRORS: tuple[type[httpx.RequestError], ...] = (
    httpx.ReadTimeout,
    httpx.ConnectTimeout,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)
RETRY_BACKOFF_SECONDS: tuple[float, ...] = (5.0, 10.0, 20.0)  # 初回 + 最大3回リトライ
RETRY_JITTER_RATIO: float = 0.25  # ベース待機時間の 0〜25% を加算
MAX_RETRY_AFTER_SECONDS: float = 60.0  # これを超える Retry-After は長時間待機とみなし中止

# ==========================================
# 1. クレンジング・正規化ユーティリティ
# ==========================================
def normalize_text(text: str) -> str:
    """NFKC正規化と余分な空白除去"""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_for_key(name: str) -> str:
    """名寄せキー用の物件名正規化（スペースや中黒・ハイフンをすべて除去）"""
    name = normalize_text(name)
    return re.sub(r"[\s・･\-‐ー]", "", name)


def parse_price_man(price_str: str) -> float:
    """'1億2000万円' や '4980万円' を万円単位のfloatに変換（未定などは0）"""
    s = normalize_text(price_str).replace(",", "")
    total = 0.0
    oku_match = re.search(r"(\d+)億", s)
    man_match = re.search(r"(\d+(?:\.\d+)?)万", s)
    if oku_match:
        total += float(oku_match.group(1)) * 10000
    if man_match:
        total += float(man_match.group(1))
    return total


def parse_area(area_str: str) -> float:
    """'82.45m2（壁芯）' などから面積(float)を抽出"""
    s = normalize_text(area_str)
    m = re.search(r"(\d+(?:\.\d+)?)\s*m", s)
    return float(m.group(1)) if m else 0.0


def parse_walk_minutes(station_str: str) -> int:
    """'ＪＲ山手線「渋谷」徒歩7分' から徒歩分数(int)を抽出"""
    s = normalize_text(station_str)
    m = re.search(r"歩\s*(\d+)\s*分", s)
    return int(m.group(1)) if m else 999


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Retry-After ヘッダー（秒数または HTTP-date）を待機秒数へ変換する"""
    # 1. 未指定・空文字は即終了
    if not value or not (text := value.strip()):
        return None

    # 2. 秒数形式（例: "30"）
    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)

    # 3. 数値でなければHTTP-date 形式（例: "Mon, 07 Dec 2026 00:05:00 GMT"）で解釈を試みる
    try:
        retry_at = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if retry_at is None:
        return None

    # 4. naive datetime 対策（tzinfo がなければ UTC とみなす）
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)

    # 5. 差分秒数を返す。過去日時は0.0
    return max(0.0, (retry_at - current).total_seconds())


def compute_retry_wait(base_delay: float, retry_after: float | None) -> float:
    """Retry-After があればそれを尊重し、なければ指数バックオフ + Jitter を返す"""
    if retry_after is not None:
        return retry_after
    jitter = random.uniform(0.0, base_delay * RETRY_JITTER_RATIO)
    return base_delay + jitter


def _is_tls_cert_verification_error(exc: BaseException) -> bool:
    """例外チェーン内に恒久的なTLS証明書検証エラーが含まれるか判定する"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def get_with_retry(client: httpx.Client, url: httpx.URL, *, page: int) -> httpx.Response:
    """一時的な通信障害および一時的な HTTP エラーをリトライする"""
    max_retries = len(RETRY_BACKOFF_SECONDS)
    max_attempts = max_retries + 1

    for attempt in range(1, max_attempts + 1):
        request_error: httpx.RequestError | None = None
        try:
            resp = client.get(url)
        except RETRYABLE_REQUEST_ERRORS as exc:
            if _is_tls_cert_verification_error(exc):
                raise
            request_error = exc
            reason = type(exc).__name__
            retry_after = None
        else:
            if resp.status_code not in RETRYABLE_STATUS_CODES:
                resp.raise_for_status()
                return resp

            reason = f"status={resp.status_code}"
            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
            if retry_after is not None and retry_after > MAX_RETRY_AFTER_SECONDS:
                logger.error(
                    "SUUMO取得が制限されています (%dページ目, 試行=%d/%d回目, %s, "
                    "Retry-After=%.1f秒 > 上限%.1f秒)。処理を中止します。",
                    page,
                    attempt,
                    max_attempts,
                    reason,
                    retry_after,
                    MAX_RETRY_AFTER_SECONDS,
                )
                raise RuntimeError(
                    f"SUUMOのRetry-Afterが長時間({retry_after:.1f}秒)のため取得を中止しました "
                    f"({reason}, {page}ページ目)。"
                )

        if attempt == max_attempts:
            logger.error(
                "SUUMO取得のリトライ上限に到達しました (%dページ目, 試行=%d/%d回目, %s)。",
                page,
                attempt,
                max_attempts,
                reason,
            )
            if request_error is not None:
                raise request_error
            resp.raise_for_status()

        wait_seconds = compute_retry_wait(RETRY_BACKOFF_SECONDS[attempt - 1], retry_after)
        logger.warning(
            "SUUMO取得で一時エラーが発生しました (%dページ目, 試行=%d/%d回目, %s, "
            "リトライ=%d/%d回目, 待機=%.2f秒)。",
            page,
            attempt,
            max_attempts,
            reason,
            attempt,
            max_retries,
            wait_seconds,
        )
        time.sleep(wait_seconds)

    raise AssertionError("unreachable")


# ==========================================
# 2. SUUMOスクレイピング処理
# ==========================================
def fetch_all_properties(base_url: str) -> List[Dict[str, Any]]:
    """検索結果ページを巡回し、全物件の生データを抽出する"""
    if not base_url:
        raise ValueError("環境変数 SUUMO_SEARCH_URL が設定されていません。")

    raw_items: List[Dict[str, Any]] = []
    url = httpx.URL(base_url)
    page = 1
    expected_count = None
    seen_count = 0
    seen_pages: set[tuple[str, ...]] = set()

    with httpx.Client(headers=HEADERS, timeout=30.0, follow_redirects=True) as client:
        while True:
            resp = get_with_retry(client, url.copy_set_param("page", page), page=page)
            soup = BeautifulSoup(resp.text, "html.parser")

            counts = {
                int(match[1].replace(",", ""))
                for node in soup.select(".pagination_set-hit")
                if (match := re.fullmatch(r"([\d,]+)\s*件", normalize_text(node.get_text())))
            }
            if len(counts) != 1:
                raise RuntimeError(f"SUUMOの検索結果件数を確認できませんでした ({page}ページ目)。")
            count = counts.pop()
            if expected_count is None:
                expected_count = count
            if count != expected_count:
                raise RuntimeError("クロール中にSUUMOの検索結果件数が変わりました。")

            units = soup.select("div.property_unit")
            if not units and expected_count:
                raise RuntimeError(f"SUUMOの物件一覧を取得できませんでした ({page}ページ目)。")

            page_links = []
            for unit in units:
                title_el = unit.select_one("h2.property_unit-title a")
                href = title_el.get("href") if title_el else None
                if not href:
                    raise RuntimeError(f"SUUMOの物件リンクを取得できませんでした ({page}ページ目)。")
                page_links.append(href)
                detail_url = f"https://suumo.jp{href}" if href.startswith("/") else href

                info_map: Dict[str, str] = {}
                for dl in unit.select("div.dottable-line dl"):
                    dt = dl.select_one("dt")
                    dd = dl.select_one("dd")
                    if dt and dd:
                        info_map[normalize_text(dt.text)] = normalize_text(dd.text)

                # 広告文を含む見出しより、SUUMOの「物件名」欄を優先する。
                name = info_map.get("物件名") or normalize_text(title_el.text)

                if not info_map.get("販売価格") or not info_map.get("専有面積"):
                    raise RuntimeError(f"SUUMOの価格または面積の欄を確認できませんでした ({page}ページ目)。")
                price_man = parse_price_man(info_map["販売価格"])
                area_m2 = parse_area(info_map["専有面積"])
                if price_man <= 0 or area_m2 <= 0:
                    continue

                station_raw = info_map.get("沿線・駅", "")
                walk_min = parse_walk_minutes(station_raw)
                layout = info_map.get("間取り", "")
                built_date = info_map.get("築年月", "")
                address = info_map.get("所在地", "")

                # 単価計算
                m2_price = round(price_man / area_m2, 1)
                tsubo_price = round(price_man / (area_m2 * 0.3025), 1)

                # 名寄せ用ユニークID
                unique_id = f"{normalize_for_key(name)}_{area_m2:.2f}_{layout}_{built_date}"

                raw_items.append(
                    {
                        "unique_id": unique_id,
                        "name": name,
                        "price_man": price_man,
                        "tsubo_price": tsubo_price,
                        "m2_price": m2_price,
                        "area_m2": area_m2,
                        "layout": layout,
                        "station": station_raw,
                        "walk_min": walk_min,
                        "built_date": built_date,
                        "address": address,
                        "url": detail_url,
                    }
                )

            next_link = soup.select_one("div.pagination p.pagination-parts a:-soup-contains('次へ')")
            signature = tuple(page_links)
            if signature in seen_pages:
                raise RuntimeError(f"SUUMOから同じ検索結果ページが返されました ({page}ページ目)。")
            seen_pages.add(signature)
            seen_count += len(units)
            has_next = bool(next_link and next_link.get("href"))
            if seen_count > expected_count or has_next != (seen_count < expected_count):
                raise RuntimeError(
                    f"SUUMOの検索結果に未取得または重複したページがあります ({seen_count}/{expected_count}件)。"
                )
            if not has_next:
                break

            page += 1
            time.sleep(2.5)

    return raw_items


# ==========================================
# 3. Slack通知処理
# ==========================================
def post_slack_message(webhook_url: str, text: str) -> None:
    transport = httpx.HTTPTransport(local_address="0.0.0.0")
    with httpx.Client(transport=transport, timeout=30.0) as client:
        client.post(webhook_url, json={"text": text}).raise_for_status()


def send_slack_notification(today_str: str, total_raw: int, result: Dict[str, Any]) -> None:
    """Slack Incoming Webhookで日次サマリーを送信"""
    if not SLACK_WEBHOOK_URL:
        print("SLACK_WEBHOOK_URL が未設定のためSlack通知をスキップします。")
        return

    items = result["ranked_items"]
    new_items = [x for x in items if x["status"] == "🆕 新着"]
    down_items = [x for x in items if x["status"] == "📉 値下げ"]
    up_items = [x for x in items if x["status"] == "📈 値上げ"]
    top5_items = items[:5]

    lines = [
        f"*🏠 中古マンション日次レポート ({today_str})*",
        f"該当：{len(items)}棟/室（延べ掲載 {total_raw}枠 / 80㎡以上・徒歩10分以内・築15年以内）\n",
    ]

    lines.append(f"*🆕 前回更新からの新着物件 ({len(new_items)}件)*")
    if new_items:
        for x in new_items[:5]:
            lines.append(
                f"• <{x['url']}|{x['name']}>：*{x['price_man']:,.0f}万円* "
                f"（坪 {x['tsubo_price']}万 / {x['area_m2']}㎡・{x['layout']} / 歩{x['walk_min']}分）"
            )
        if len(new_items) > 5:
            lines.append(f"  _他 {len(new_items) - 5}件はシート参照_")
    else:
        lines.append("• なし")

    lines.append(f"\n*📉 前回更新からの値下げ物件 ({len(down_items)}件)*")
    if down_items:
        for x in down_items[:5]:
            old_p = x["price_man"] - x["price_diff"]
            lines.append(
                f"• <{x['url']}|{x['name']}>：{old_p:,.0f}万円 → *{x['price_man']:,.0f}万円* "
                f"(*{x['price_diff']:+.0f}万* / 坪 {x['tsubo_price']}万)"
            )
    else:
        lines.append("• なし")

    lines.append(f"\n*📈 前回更新からの値上げ物件 ({len(up_items)}件)*")
    if up_items:
        for x in up_items[:5]:
            old_p = x["price_man"] - x["price_diff"]
            lines.append(
                f"• <{x['url']}|{x['name']}>：{old_p:,.0f}万円 → *{x['price_man']:,.0f}万円* "
                f"(*{x['price_diff']:+.0f}万* / 坪 {x['tsubo_price']}万)"
            )
        if len(up_items) > 5:
            lines.append(f"  _他 {len(up_items) - 5}件はシート参照_")
    else:
        lines.append("• なし")

    lines.append("\n*🏆 坪単価ランキング TOP5*")
    for x in top5_items:
        lines.append(
            f"{x['rank']}位 <{x['url']}|{x['name']}>：*坪 {x['tsubo_price']}万円* "
            f"（{x['price_man']:,.0f}万円 / {x['area_m2']}㎡ / 歩{x['walk_min']}分 / {x['built_date']}）"
        )

    lines.append(
        f"\n📊 <{result['summary_url']}|*最新ランキングシートを開く*> ｜ "
        f"🗂️ <{result['raw_url']}|*Raw履歴シートを開く*>"
    )

    post_slack_message(SLACK_WEBHOOK_URL, "\n".join(lines))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(description="SUUMOの日次履歴を更新する")
    parser.add_argument("--date", type=date.fromisoformat, help="指定日の保存済みデータを再送する")
    options = parser.parse_args()
    today_str = (options.date or datetime.now(ZoneInfo("Asia/Tokyo")).date()).isoformat()
    stage = "設定の確認"
    try:
        if not SPREADSHEET_ID or not re.fullmatch(r"[A-Za-z0-9_-]+", SPREADSHEET_ID):
            raise ValueError("環境変数 SPREADSHEET_ID を確認してください。")

        state_dir = SUUMO_DATA_DIR / SPREADSHEET_ID
        snapshot_path = state_dir / "snapshots" / f"{today_str}.json"
        stage = "実行ロックの取得"
        with run_lock(state_dir):
            stage = "保存済みスナップショットの読み込み"
            if snapshot_path.exists():
                snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
                if snapshot["date"] != today_str or not isinstance(snapshot["items"], list):
                    raise RuntimeError(f"保存済みデータの形式を確認してください ({today_str})。")
                raw_items = snapshot["items"]
            elif options.date:
                raise RuntimeError(f"{today_str} の保存済みデータがありません。")
            else:
                stage = "SUUMO取得"
                raw_items = fetch_all_properties(SUUMO_SEARCH_URL)
                if not raw_items:
                    raise RuntimeError("SUUMOから物件が1件も取得できませんでした。")
                stage = "スナップショット保存"
                write_json(snapshot_path, {"date": today_str, "items": raw_items})

            stage = "Google Sheets同期"
            result = sync_with_spreadsheet(
                today_str, raw_items, SPREADSHEET_ID, GOOGLE_CREDENTIALS_PATH, state_dir / "pending.json"
            )

        if result is None:
            print(f"[{today_str}] 履歴は保存済みです。")
            return

        stage = "Slackサマリー送信"
        send_slack_notification(today_str, len(raw_items), result)
        print(
            f"[{today_str}] 完了: 名寄せ前 {len(raw_items)}件 -> "
            f"名寄せ後 {len(result['ranked_items'])}件"
        )

    except Exception as exc:
        # 外部ライブラリの例外メッセージには URL や認証情報が含まれることがある。
        error_detail = f"失敗工程: {stage}\n例外型: {type(exc).__name__}"
        logger.error("[%s] %s", today_str, error_detail.replace("\n", " / "))
        if SLACK_WEBHOOK_URL:
            try:
                post_slack_message(
                    SLACK_WEBHOOK_URL,
                    f"⚠️ *SUUMO日次クローラー エラー発生 ({today_str})*\n{error_detail}",
                )
            except Exception as notification_error:
                logger.error("Slackエラー通知の送信に失敗しました (%s)。", type(notification_error).__name__)
        raise


def cli() -> int:
    try:
        main()
    except Exception:
        # main() が記録済みの失敗は終了コードで伝え、例外メッセージを標準エラーに出さない。
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
