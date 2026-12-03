import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any, TypeVar

import gspread
from google.auth.exceptions import TransportError
from google.oauth2.service_account import Credentials
from gspread.exceptions import APIError
from requests.exceptions import ChunkedEncodingError, ConnectionError, SSLError, Timeout

from .ranking import deduplicate_and_rank
from .state import write_json


logger = logging.getLogger(__name__)
T = TypeVar("T")
Cell = dict[str, str | int | float]
CellRow = list[Cell]
RAW_HEADER = [
    "取得日", "ユニークID", "物件名", "販売価格(万円)", "坪単価(万円)", "平米単価(万円)",
    "専有面積(㎡)", "間取り", "所在地", "沿線・駅", "徒歩(分)", "築年月", "掲載枠数", "SUUMO URL",
]
SUMMARY_HEADER = [
    "順位", "ステータス", "物件名", "販売価格(万円)", "前回比(万円)", "坪単価(万円)",
    "平米単価(万円)", "専有面積(㎡)", "間取り", "最寄駅・徒歩", "築年月", "掲載枠数",
    "SUUMO URL", "更新日",
]
MANAGED_COLUMNS = len(RAW_HEADER)


def is_transient_google_error(exc: Exception) -> bool:
    if isinstance(exc, APIError):
        return exc.response.status_code in (408, 429, 500, 502, 503, 504)
    if isinstance(exc, SSLError) or isinstance(exc.__cause__, SSLError):
        return False
    return isinstance(exc, (TransportError, Timeout, ConnectionError, ChunkedEncodingError))


def retry_google_request(operation: str, request: Callable[[], T]) -> T:
    for delay in (2, 4):
        try:
            return request()
        except Exception as exc:
            if not is_transient_google_error(exc):
                raise

        logger.warning("%sで一時的な通信エラーが発生したため、%s秒後に再試行します。", operation, delay)
        time.sleep(delay)

    return request()


def get_or_create_worksheet(
    spreadsheet: gspread.Spreadsheet, title: str, rows: int
) -> gspread.Worksheet:
    def find_or_create() -> gspread.Worksheet:
        try:
            return spreadsheet.worksheet(title)
        except gspread.WorksheetNotFound:
            pass

        try:
            return spreadsheet.add_worksheet(title=title, rows=rows, cols=15)
        except APIError as exc:
            if exc.response.status_code != 400:
                raise
            # 作成が遅れて完了した場合、同名のタブを取得する。
            try:
                return spreadsheet.worksheet(title)
            except gspread.WorksheetNotFound:
                raise exc from None

    return retry_google_request(f"シート「{title}」の取得・作成", find_or_create)


def cell_row(values: Sequence[str | int | float]) -> CellRow:
    return [
        {} if value == "" else {"stringValue" if isinstance(value, str) else "numberValue": value}
        for value in values
    ]


def read_cells(
    sheet: gspread.Spreadsheet, title: str, start_row: int, end_row: int, grid_rows: int
) -> list[CellRow]:
    last_row = min(end_row, grid_rows)
    if start_row >= last_row:
        return []

    metadata = sheet.fetch_sheet_metadata(
        params={
            "ranges": f"'{title}'!A{start_row + 1}:N{last_row}",
            "fields": "sheets(data(rowData(values(userEnteredValue))))",
        }
    )
    grid = (metadata["sheets"][0].get("data") or [{}])[0]
    rows = []
    for row in grid.get("rowData", []):
        cells = [cell.get("userEnteredValue", {}) for cell in row.get("values", [])]
        rows.append(cells + [{} for _ in range(MANAGED_COLUMNS - len(cells))])
    return rows


def pad_rows(rows: list[CellRow], size: int) -> list[CellRow]:
    return rows + [[{} for _ in range(MANAGED_COLUMNS)] for _ in range(size - len(rows))]


@dataclass(frozen=True)
class SheetUpdate:
    title: str
    sheet_id: int
    start_row: int
    before: list[CellRow]
    after: list[CellRow]

    @property
    def end_row(self) -> int:
        return self.start_row + len(self.after)

    def request(self) -> dict[str, Any]:
        return {
            "updateCells": {
                "range": {
                    "sheetId": self.sheet_id,
                    "startRowIndex": self.start_row,
                    "endRowIndex": self.end_row,
                    "startColumnIndex": 0,
                    "endColumnIndex": MANAGED_COLUMNS,
                },
                "fields": "userEnteredValue",
                "rows": [
                    {"values": [{"userEnteredValue": cell} if cell else {} for cell in row]}
                    for row in self.after
                ],
            }
        }


def apply_updates(sheet: gspread.Spreadsheet, updates: list[SheetUpdate]) -> None:
    expected = [update.after for update in updates]
    original = [update.before for update in updates]

    def read_targets() -> tuple[list[list[CellRow]], dict[int, int]]:
        metadata = sheet.fetch_sheet_metadata(
            params={"fields": "sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))"}
        )
        properties = {item["properties"]["sheetId"]: item["properties"] for item in metadata["sheets"]}
        observed = []
        row_counts = {}
        for update in updates:
            props = properties.get(update.sheet_id)
            if (
                props is None
                or props["title"] != update.title
                or props["gridProperties"]["columnCount"] < MANAGED_COLUMNS
            ):
                raise RuntimeError(f"更新対象のシート構成が変わりました: {update.title}")
            grid_rows = props["gridProperties"]["rowCount"]
            cells = read_cells(sheet, update.title, update.start_row, update.end_row, grid_rows)
            observed.append(pad_rows(cells, len(update.after)))
            row_counts[update.sheet_id] = grid_rows
        return observed, row_counts

    def write_if_needed() -> None:
        observed, row_counts = read_targets()
        if observed == expected:
            return
        if observed != original:
            raise RuntimeError("更新先の値が変わったため、保存済みのデータを保護して停止しました。")

        requests = []
        for update in updates:
            if update.end_row > row_counts[update.sheet_id]:
                requests.append({
                    "updateSheetProperties": {
                        "properties": {
                            "sheetId": update.sheet_id,
                            "gridProperties": {"rowCount": update.end_row},
                        },
                        "fields": "gridProperties.rowCount",
                    }
                })
            requests.append(update.request())
        sheet.batch_update({"requests": requests})

        observed, _ = read_targets()
        if observed != expected:
            raise RuntimeError("書き込んだデータを確認できませんでした。更新内容をローカルに保持しました。")

    try:
        retry_google_request("履歴とランキングの更新", write_if_needed)
    except Exception as exc:
        if not is_transient_google_error(exc):
            raise
        observed, _ = retry_google_request("更新結果の照合", read_targets)
        if observed != expected:
            raise


def raw_values(day: str, item: dict[str, Any]) -> list[str | int | float]:
    return [
        day, item["unique_id"], item["name"], item["price_man"], item["tsubo_price"],
        item["m2_price"], item["area_m2"], item["layout"], item["address"], item["station"],
        item["walk_min"], item["built_date"], item["listing_count"], item["url"],
    ]


def summary_values(day: str, item: dict[str, Any]) -> list[str | int | float]:
    diff = f"{item['price_diff']:+.1f}" if item["price_diff"] else "0"
    return [
        item["rank"], item["status"], item["name"], item["price_man"], diff, item["tsubo_price"],
        item["m2_price"], item["area_m2"], item["layout"], item["station"], item["built_date"],
        item["listing_count"], item["url"], day,
    ]


def append_history(
    sheet: gspread.Spreadsheet, raw: gspread.Worksheet, used_rows: int, rows: list[CellRow]
) -> SheetUpdate:
    first_row = read_cells(sheet, raw.title, 0, 1, raw.row_count)
    if (used_rows or (first_row and any(first_row[0]))) and (
        not first_row or first_row[0] != cell_row(RAW_HEADER)
    ):
        raise RuntimeError("Raw_History のヘッダーが一致しません。")
    if used_rows == 0:
        rows = [cell_row(RAW_HEADER), *rows]
    before = read_cells(sheet, raw.title, used_rows, used_rows + len(rows), raw.row_count)
    if any(any(row) for row in before):
        raise RuntimeError("Raw_History の追記先に既存データがあります。")
    return SheetUpdate(raw.title, raw.id, used_rows, pad_rows(before, len(rows)), rows)


def update_ranking(
    sheet: gspread.Spreadsheet, summary: gspread.Worksheet, day: str, rows: list[CellRow]
) -> SheetUpdate | None:
    existing = read_cells(sheet, summary.title, 0, summary.row_count, summary.row_count)
    if not any(any(row) for row in existing):
        after = [cell_row(SUMMARY_HEADER), *rows]
        return SheetUpdate(summary.title, summary.id, 0, pad_rows([], len(after)), after)
    if existing[0] != cell_row(SUMMARY_HEADER):
        raise RuntimeError("Summary_Ranking のヘッダーが一致しません。")

    ranking = existing[1:]
    previous_day = ranking[0][-1].get("stringValue", "") if ranking else ""
    if previous_day and isinstance(previous_day, str):
        date.fromisoformat(previous_day)
        if previous_day > day:
            return None

    owned_rows = 0
    for rank, row in enumerate(ranking, start=1):
        if not previous_day or row[-1] != {"stringValue": previous_day} or row[0] != {"numberValue": rank}:
            break
        owned_rows += 1
    if any(any(row) for row in ranking[owned_rows:len(rows)]):
        raise RuntimeError("Summary_Ranking の更新範囲に既存データがあります。")
    height = max(owned_rows, len(rows))
    return SheetUpdate(
        summary.title, summary.id, 1, pad_rows(ranking[:height], height), pad_rows(rows, height)
    )


def sync_with_spreadsheet(
    day: str,
    raw_items: list[dict[str, Any]],
    spreadsheet_id: str,
    credentials_path: str,
    pending_path: Path,
) -> dict[str, Any] | None:
    if not raw_items:
        raise ValueError("保存済みデータに物件が含まれていません。")
    creds = Credentials.from_service_account_file(
        credentials_path, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    client = gspread.authorize(creds)
    client.set_timeout((5, 30))
    sheet = retry_google_request("スプレッドシートへの接続", lambda: client.open_by_key(spreadsheet_id))

    if pending_path.exists():
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        if pending["spreadsheet_id"] != sheet.id:
            raise RuntimeError("保留中の更新先が一致しません。")
        apply_updates(sheet, [SheetUpdate(**update) for update in pending["updates"]])
        pending_path.unlink()
        logger.info("保留中のシート更新を確認しました (%s)。", pending["date"])

    raw = get_or_create_worksheet(sheet, "Raw_History", rows=2000)
    history = retry_google_request(
        "履歴の読み込み", lambda: raw.get(f"A1:D{raw.row_count}", value_render_option="UNFORMATTED_VALUE")
    )
    past_rows = [row for row in history[1:] if row and row[0]]
    if any(row[0] == day for row in past_rows):
        return None

    history_dates = set()
    for row in past_rows:
        try:
            parsed = date.fromisoformat(row[0])
        except (ValueError, TypeError):
            continue
        history_dates.add(parsed.isoformat())
    earlier_dates = [history_date for history_date in history_dates if history_date < day]
    previous_day = max(earlier_dates, default=None)
    previous_prices = {}
    for row in past_rows:
        if row[0] != previous_day or len(row) < 4:
            continue
        try:
            price = float(row[3])
        except (ValueError, TypeError):
            continue
        previous_prices[row[1]] = min(price, previous_prices.get(row[1], price))

    ranked = deduplicate_and_rank(raw_items, previous_prices)
    summary = get_or_create_worksheet(sheet, "Summary_Ranking", rows=200)
    raw_update = retry_google_request(
        "履歴の追記先の確認",
        lambda: append_history(sheet, raw, len(history), [cell_row(raw_values(day, item)) for item in ranked]),
    )
    updates = [raw_update]
    if not any(history_date > day for history_date in history_dates):
        summary_update = retry_google_request(
            "ランキングの更新先の確認",
            lambda: update_ranking(
                sheet, summary, day, [cell_row(summary_values(day, item)) for item in ranked]
            ),
        )
        if summary_update:
            updates.append(summary_update)

    write_json(pending_path, {
        "spreadsheet_id": sheet.id,
        "date": day,
        "updates": [asdict(update) for update in updates],
    })
    apply_updates(sheet, updates)
    pending_path.unlink()
    return {
        "ranked_items": ranked,
        "summary_url": f"https://docs.google.com/spreadsheets/d/{sheet.id}/edit#gid={summary.id}",
        "raw_url": f"https://docs.google.com/spreadsheets/d/{sheet.id}/edit#gid={raw.id}",
    }


