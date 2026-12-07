import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from requests.exceptions import ReadTimeout

from suumo_weekly_tracker import main, sheets
from suumo_weekly_tracker.state import run_lock


def search_page(total: int, href: str, *, next_page: bool = False) -> str:
    pagination = '<div class="pagination"><p class="pagination-parts"><a href="?page=2">次へ</a></p></div>'
    return f"""
    <div class="pagination_set-hit">{total} 件</div>
    <div class="property_unit">
      <h2 class="property_unit-title"><a href="{href}">物件名</a></h2>
      <div class="dottable-line">
        <dl><dt>販売価格</dt><dd>4980万円</dd></dl>
        <dl><dt>専有面積</dt><dd>83.0m²</dd></dl>
      </div>
    </div>
    {pagination if next_page else ""}
    """


class CrawlTests(unittest.TestCase):
    def crawl(self, pages):
        def respond(request):
            return httpx.Response(200, text=pages[int(request.url.params["page"]) - 1])

        client = httpx.Client(transport=httpx.MockTransport(respond))
        with patch.object(main.httpx, "Client", return_value=client), patch.object(main.time, "sleep"):
            return main.fetch_all_properties("https://example.invalid/search?area=sendai")

    def test_accepts_a_complete_crawl(self):
        results = self.crawl([search_page(2, "/one", next_page=True), search_page(2, "/two")])
        self.assertEqual(len(results), 2)

    def test_rejects_missing_and_repeated_pages(self):
        cases = [
            [search_page(2, "/one")],
            [search_page(2, "/one", next_page=True), "<html>Access limited</html>"],
            [search_page(2, "/one", next_page=True), search_page(2, "/one")],
        ]
        for pages in cases:
            with self.subTest(pages=len(pages)), self.assertRaises(RuntimeError):
                self.crawl(pages)

    def test_sends_explicit_user_agent_and_accept_language(self):
        captured_headers: list[httpx.Headers] = []
        real_client = httpx.Client

        def respond(request: httpx.Request) -> httpx.Response:
            captured_headers.append(request.headers)
            return httpx.Response(200, text=search_page(1, "/one"))

        def build_client(*args, **kwargs) -> httpx.Client:
            return real_client(*args, transport=httpx.MockTransport(respond), **kwargs)

        with (
            patch.object(main.httpx, "Client", side_effect=build_client),
            patch.object(main.time, "sleep"),
        ):
            main.fetch_all_properties("https://example.invalid/search?area=sendai")

        self.assertEqual(len(captured_headers), 1)
        user_agent = captured_headers[0]["User-Agent"]
        self.assertTrue(user_agent.startswith("suumo-weekly-tracker/"))
        self.assertNotIn("Mozilla/", user_agent)
        self.assertNotIn("Chrome/", user_agent)
        self.assertEqual(captured_headers[0]["Accept-Language"], "ja-JP,ja;q=0.9")

class StateTests(unittest.TestCase):
    def test_google_failure_preserves_snapshot_for_the_next_run(self):
        with (
            TemporaryDirectory() as directory,
            patch.object(main, "SUUMO_DATA_DIR", Path(directory)),
            patch.object(main, "SPREADSHEET_ID", "test-id"),
            patch.object(main, "SLACK_WEBHOOK_URL", ""),
            patch.object(main, "fetch_all_properties", return_value=[{"unique_id": "test"}]) as fetch,
            patch.object(main, "sync_with_spreadsheet", side_effect=ReadTimeout) as sync,
            patch.object(sys, "argv", ["suumo-tracker"]),
        ):
            with self.assertRaises(ReadTimeout):
                main.main()
            snapshot = next(Path(directory).glob("test-id/snapshots/*.json"))
            self.assertEqual(json.loads(snapshot.read_text())["items"], [{"unique_id": "test"}])
            sync.side_effect = None
            sync.return_value = None
            with patch.object(sys, "argv", ["suumo-tracker", "--date", snapshot.stem]):
                main.main()
            fetch.assert_called_once()
            self.assertEqual(sync.call_args.args[1], [{"unique_id": "test"}])

    def test_failed_crawl_never_publishes_or_saves_partial_data(self):
        with (
            TemporaryDirectory() as directory,
            patch.object(main, "SUUMO_DATA_DIR", Path(directory)),
            patch.object(main, "SPREADSHEET_ID", "test-id"),
            patch.object(main, "SLACK_WEBHOOK_URL", ""),
            patch.object(main, "fetch_all_properties", side_effect=RuntimeError("incomplete")),
            patch.object(main, "sync_with_spreadsheet") as sync,
            patch.object(sys, "argv", ["suumo-tracker"]),
        ):
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                main.main()
            sync.assert_not_called()
            self.assertEqual(list(Path(directory).rglob("*.json")), [])

    def test_second_writer_cannot_acquire_the_lock(self):
        with TemporaryDirectory() as directory, run_lock(Path(directory)):
            with self.assertRaisesRegex(RuntimeError, "実行中"), run_lock(Path(directory)):
                self.fail("The second writer acquired the lock")


class SheetUpdateTests(unittest.TestCase):
    def setUp(self):
        self.book = Mock()
        self.book.fetch_sheet_metadata.return_value = {
            "sheets": [{
                "properties": {
                    "sheetId": 1, "title": "Raw_History",
                    "gridProperties": {"rowCount": 10, "columnCount": 26},
                }
            }]
        }
        self.record = sheets.cell_row(["2026-12-04", "test-id", *[""] * 12])
        self.update = sheets.SheetUpdate("Raw_History", 1, 8, sheets.pad_rows([], 1), [self.record])

    def test_lost_response_reuses_confirmed_write(self):
        self.book.batch_update.side_effect = ReadTimeout
        with (
            patch.object(sheets, "read_cells", side_effect=[[], [self.record]]),
            patch.object(sheets.time, "sleep"),
        ):
            sheets.apply_updates(self.book, [self.update])
        self.book.batch_update.assert_called_once()

    def test_uncommitted_timeout_retries_the_same_rectangle(self):
        self.book.batch_update.side_effect = [ReadTimeout(), {}]
        with (
            patch.object(sheets, "read_cells", side_effect=[[], [], [self.record]]),
            patch.object(sheets.time, "sleep"),
        ):
            sheets.apply_updates(self.book, [self.update])
        first, second = self.book.batch_update.call_args_list
        self.assertEqual(first, second)
        updated = first.args[0]["requests"][0]["updateCells"]["range"]
        self.assertEqual((updated["startRowIndex"], updated["endRowIndex"]), (8, 9))
        self.assertEqual((updated["startColumnIndex"], updated["endColumnIndex"]), (0, 14))

    def test_native_formula_collision_prevents_replay(self):
        occupied = sheets.pad_rows([], 1)
        occupied[0][0] = {"formulaValue": '=IF(FALSE,1,"")'}
        with patch.object(sheets, "read_cells", return_value=occupied):
            with self.assertRaisesRegex(RuntimeError, "既存|変わった"):
                sheets.apply_updates(self.book, [self.update])
        self.book.batch_update.assert_not_called()

    def test_growth_and_data_share_one_request(self):
        update = sheets.SheetUpdate("Raw_History", 1, 10, self.update.before, self.update.after)
        with patch.object(sheets, "read_cells", side_effect=[[], [self.record]]):
            sheets.apply_updates(self.book, [update])
        requests = self.book.batch_update.call_args.args[0]["requests"]
        self.assertEqual(requests[0]["updateSheetProperties"]["properties"]["gridProperties"]["rowCount"], 11)
        self.assertEqual(requests[1]["updateCells"]["range"]["startRowIndex"], 10)

    def test_shorter_ranking_clears_only_old_generated_rows(self):
        old_date = "2026-12-03"
        old_rows = [sheets.cell_row([rank, *[""] * 12, old_date]) for rank in (1, 2, 3)]
        manual = sheets.cell_row(["メモ", *[""] * 13])
        sheet = Mock(title="Summary_Ranking", id=0, row_count=100)
        replacement = sheets.cell_row([1, *[""] * 12, "2026-12-04"])
        with patch.object(sheets, "read_cells", return_value=[
            sheets.cell_row(sheets.SUMMARY_HEADER), *old_rows, manual,
        ]):
            update = sheets.update_ranking(self.book, sheet, "2026-12-04", [replacement])
        self.assertEqual(update.start_row, 1)
        self.assertEqual(update.before, old_rows)
        self.assertEqual(update.after, sheets.pad_rows([replacement], 3))


if __name__ == "__main__":
    unittest.main()
