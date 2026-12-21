import json
import ssl
import sys
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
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

    def crawl_responses(self, responses: list[httpx.Response | Exception]):
        """レスポンスまたは通信例外を順番に返すモックで取得する"""
        iterator = iter(responses)
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            response = next(iterator)
            if isinstance(response, Exception):
                raise response
            return response

        client = httpx.Client(headers=main.HEADERS, transport=httpx.MockTransport(respond))
        with (
            patch.object(main.httpx, "Client", return_value=client),
            patch.object(main.time, "sleep") as sleep_mock,
            patch.object(main.random, "uniform", return_value=0.5) as uniform_mock,
        ):
            results = main.fetch_all_properties("https://example.invalid/search?area=sendai")
        return results, requests, sleep_mock, uniform_mock

    def test_retries_same_page_after_read_timeout(self):
        responses = [
            httpx.Response(200, text=search_page(2, "/one", next_page=True)),
            httpx.ReadTimeout("The read operation timed out"),
            httpx.Response(200, text=search_page(2, "/two")),
        ]
        with self.assertLogs(main.logger, level="WARNING") as logs:
            results, requests, sleep_mock, _ = self.crawl_responses(responses)

        self.assertEqual(len(results), 2)
        self.assertEqual([request.url.params["page"] for request in requests], ["1", "2", "2"])
        self.assertEqual(requests[1].url, requests[2].url)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [2.5, 5.5])
        self.assertIn("2ページ目, 試行=1/4回目, ReadTimeout", logs.output[0])

    def test_retries_on_503_and_succeeds(self):
        responses = [
            httpx.Response(503),
            httpx.Response(503),
            httpx.Response(200, text=search_page(1, "/one")),
        ]
        with self.assertLogs(main.logger, level="WARNING") as logs:
            results, requests, sleep_mock, _ = self.crawl_responses(responses)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(requests), 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [5.5, 10.5])
        self.assertIn("status=503", logs.output[0])
        self.assertIn("リトライ=1/3回目", logs.output[0])
        self.assertIn("待機=5.50秒", logs.output[0])
        self.assertIn("リトライ=2/3回目", logs.output[1])
        self.assertIn("待機=10.50秒", logs.output[1])

    def test_retries_on_502_and_504(self):
        responses = [
            httpx.Response(502),
            httpx.Response(504),
            httpx.Response(200, text=search_page(1, "/one")),
        ]
        results, requests, sleep_mock, _ = self.crawl_responses(responses)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(requests), 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [5.5, 10.5])

    def test_fails_after_max_retries_on_consecutive_503(self):
        responses = [httpx.Response(503) for _ in range(4)]
        iterator = iter(responses)
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return next(iterator)

        client = httpx.Client(headers=main.HEADERS, transport=httpx.MockTransport(respond))
        with (
            patch.object(main.httpx, "Client", return_value=client),
            patch.object(main.time, "sleep") as sleep_mock,
            patch.object(main.random, "uniform", return_value=0.5),
            self.assertLogs(main.logger, level="WARNING") as logs,
        ):
            with self.assertRaises(httpx.HTTPStatusError) as ctx:
                main.fetch_all_properties("https://example.invalid/search?area=sendai")

        self.assertEqual(ctx.exception.response.status_code, 503)
        self.assertEqual(len(requests), 4)  # 初回 + リトライ3回
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [5.5, 10.5, 20.5])
        self.assertTrue(any("リトライ上限に到達" in line for line in logs.output))

    def test_respects_retry_after_seconds_on_429(self):
        responses = [
            httpx.Response(429, headers={"Retry-After": "12"}),
            httpx.Response(200, text=search_page(1, "/one")),
        ]
        results, requests, sleep_mock, uniform_mock = self.crawl_responses(responses)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(requests), 2)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [12.0])
        uniform_mock.assert_not_called()

    def test_respects_retry_after_http_date_on_429(self):
        # 1. parse_retry_after 単体で日時差分を厳密検証
        fixed_now = datetime(2026, 12, 7, 0, 0, 0, tzinfo=timezone.utc)
        header_value = format_datetime(fixed_now + timedelta(seconds=18), usegmt=True)
        self.assertEqual(main.parse_retry_after(header_value, now=fixed_now), 18.0)

        # 2. 429 レスポンス経由でリトライ成功することを検証
        future_header = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=15), usegmt=True
        )
        responses = [
            httpx.Response(429, headers={"Retry-After": future_header}),
            httpx.Response(200, text=search_page(1, "/one")),
        ]
        results, requests, sleep_mock, uniform_mock = self.crawl_responses(responses)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(requests), 2)
        waited = sleep_mock.call_args_list[0].args[0]
        self.assertGreater(waited, 0.0)
        self.assertLessEqual(waited, 16.0)
        uniform_mock.assert_not_called()

    def test_aborts_immediately_when_retry_after_exceeds_limit(self):
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "3600"})

        client = httpx.Client(headers=main.HEADERS, transport=httpx.MockTransport(respond))
        with (
            patch.object(main.httpx, "Client", return_value=client),
            patch.object(main.time, "sleep") as sleep_mock,
            self.assertLogs(main.logger, level="ERROR") as logs,
        ):
            with self.assertRaisesRegex(RuntimeError, "Retry-After"):
                main.fetch_all_properties("https://example.invalid/search?area=sendai")

        self.assertEqual(len(requests), 1)
        sleep_mock.assert_not_called()
        self.assertIn("Retry-After=3600.0秒", logs.output[0])

    def test_parse_retry_after_handles_edge_cases(self):
        fixed_now = datetime(2026, 12, 7, 0, 5, 0, tzinfo=timezone.utc)
        past_header = format_datetime(fixed_now - timedelta(seconds=30), usegmt=True)
        future_header = format_datetime(fixed_now + timedelta(seconds=25), usegmt=True)

        self.assertIsNone(main.parse_retry_after(None, now=fixed_now))
        self.assertIsNone(main.parse_retry_after("", now=fixed_now))
        self.assertIsNone(main.parse_retry_after("   ", now=fixed_now))
        self.assertEqual(main.parse_retry_after(" 12.5 ", now=fixed_now), 12.5)
        self.assertEqual(main.parse_retry_after("-5", now=fixed_now), 0.0)
        self.assertIsNone(main.parse_retry_after("inf", now=fixed_now))
        self.assertIsNone(main.parse_retry_after("nan", now=fixed_now))
        self.assertEqual(main.parse_retry_after(future_header, now=fixed_now), 25.0)
        self.assertEqual(main.parse_retry_after(past_header, now=fixed_now), 0.0)
        self.assertIsNone(main.parse_retry_after("not-a-valid-header", now=fixed_now))

    def test_falls_back_to_backoff_when_retry_after_is_invalid(self):
        responses = [
            httpx.Response(429, headers={"Retry-After": "invalid"}),
            httpx.Response(200, text=search_page(1, "/one")),
        ]
        results, requests, sleep_mock, uniform_mock = self.crawl_responses(responses)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(requests), 2)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [5.5])
        uniform_mock.assert_called_once()

    def test_does_not_retry_non_retryable_status_codes(self):
        for status_code in (400, 403, 404, 500):
            with self.subTest(status_code=status_code):
                requests: list[httpx.Request] = []

                def respond(request: httpx.Request, code: int = status_code) -> httpx.Response:
                    requests.append(request)
                    return httpx.Response(code)

                client = httpx.Client(headers=main.HEADERS, transport=httpx.MockTransport(respond))
                with (
                    patch.object(main.httpx, "Client", return_value=client),
                    patch.object(main.time, "sleep") as sleep_mock,
                ):
                    with self.assertRaises(httpx.HTTPStatusError) as ctx:
                        main.fetch_all_properties("https://example.invalid/search?area=sendai")

                self.assertEqual(ctx.exception.response.status_code, status_code)
                self.assertEqual(len(requests), 1)
                sleep_mock.assert_not_called()

    def test_retries_same_page_after_remote_protocol_error(self):
        responses = [
            httpx.Response(200, text=search_page(2, "/one", next_page=True)),
            httpx.RemoteProtocolError("Server disconnected without sending a response."),
            httpx.Response(200, text=search_page(2, "/two")),
        ]
        with self.assertLogs(main.logger, level="WARNING") as logs:
            results, requests, sleep_mock, _ = self.crawl_responses(responses)

        self.assertEqual(len(results), 2)
        self.assertEqual([request.url.params["page"] for request in requests], ["1", "2", "2"])
        self.assertEqual(requests[1].url, requests[2].url)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [2.5, 5.5])
        self.assertIn("2ページ目, 試行=1/4回目, RemoteProtocolError", logs.output[0])
        self.assertIn("待機=5.50秒", logs.output[0])

    def test_fails_after_max_retries_on_consecutive_remote_protocol_errors(self):
        errors = [httpx.RemoteProtocolError(f"disconnect #{i}") for i in range(1, 5)]
        iterator = iter(errors)
        requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            raise next(iterator)

        client = httpx.Client(headers=main.HEADERS, transport=httpx.MockTransport(respond))
        with (
            patch.object(main.httpx, "Client", return_value=client),
            patch.object(main.time, "sleep") as sleep_mock,
            patch.object(main.random, "uniform", return_value=0.5),
            self.assertLogs(main.logger, level="WARNING") as logs,
        ):
            with self.assertRaises(httpx.RemoteProtocolError) as ctx:
                main.fetch_all_properties("https://example.invalid/search?area=sendai")

        self.assertIs(ctx.exception, errors[-1])
        self.assertEqual(len(requests), 4)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [5.5, 10.5, 20.5])
        self.assertTrue(any("リトライ上限に到達" in line and "RemoteProtocolError" in line for line in logs.output))

    def test_retries_transient_network_and_timeout_errors(self):
        error_classes = (
            httpx.ConnectTimeout,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
        )
        for error_cls in error_classes:
            with self.subTest(error_type=error_cls.__name__):
                responses = [
                    error_cls("transient network error"),
                    httpx.Response(200, text=search_page(1, "/one")),
                ]
                with self.assertLogs(main.logger, level="WARNING") as logs:
                    results, requests, sleep_mock, _ = self.crawl_responses(responses)

                self.assertEqual(len(results), 1)
                self.assertEqual(len(requests), 2)
                self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [5.5])
                self.assertIn(f"1ページ目, 試行=1/4回目, {error_cls.__name__}", logs.output[0])

    def test_mixed_http_503_and_remote_protocol_error_share_attempt_limit(self):
        responses = [
            httpx.Response(503),
            httpx.RemoteProtocolError("Server disconnected"),
            httpx.Response(200, text=search_page(1, "/one")),
        ]
        with self.assertLogs(main.logger, level="WARNING") as logs:
            results, requests, sleep_mock, _ = self.crawl_responses(responses)

        self.assertEqual(len(results), 1)
        self.assertEqual(len(requests), 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [5.5, 10.5])
        self.assertIn("試行=1/4回目, status=503", logs.output[0])
        self.assertIn("試行=2/4回目, RemoteProtocolError", logs.output[1])

        # 混在して上限(4試行)に達した場合は停止する
        exhausted = [
            httpx.Response(503),
            httpx.RemoteProtocolError("disconnect 1"),
            httpx.Response(503),
            httpx.RemoteProtocolError("disconnect 2"),
        ]
        iterator = iter(exhausted)
        exhausted_requests: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            exhausted_requests.append(request)
            item = next(iterator)
            if isinstance(item, Exception):
                raise item
            return item

        client = httpx.Client(headers=main.HEADERS, transport=httpx.MockTransport(respond))
        with (
            patch.object(main.httpx, "Client", return_value=client),
            patch.object(main.time, "sleep") as exhausted_sleep,
            patch.object(main.random, "uniform", return_value=0.5),
            self.assertLogs(main.logger, level="WARNING"),
        ):
            with self.assertRaises(httpx.RemoteProtocolError) as ctx:
                main.fetch_all_properties("https://example.invalid/search?area=sendai")

        self.assertIs(ctx.exception, exhausted[-1])
        self.assertEqual(len(exhausted_requests), 4)
        self.assertEqual([call.args[0] for call in exhausted_sleep.call_args_list], [5.5, 10.5, 20.5])

    def test_does_not_retry_local_protocol_invalid_url_or_tls_cert_error(self):
        # LocalProtocolError
        local_requests: list[httpx.Request] = []

        def raise_local(request: httpx.Request) -> httpx.Response:
            local_requests.append(request)
            raise httpx.LocalProtocolError("invalid local request")

        client = httpx.Client(headers=main.HEADERS, transport=httpx.MockTransport(raise_local))
        with (
            patch.object(main.httpx, "Client", return_value=client),
            patch.object(main.time, "sleep") as sleep_mock,
        ):
            with self.assertRaises(httpx.LocalProtocolError):
                main.fetch_all_properties("https://example.invalid/search?area=sendai")
        self.assertEqual(len(local_requests), 1)
        sleep_mock.assert_not_called()

        # 恒久的なTLS証明書検証エラーを原因とする ConnectError
        tls_requests: list[httpx.Request] = []

        def raise_tls(request: httpx.Request) -> httpx.Response:
            tls_requests.append(request)
            err = httpx.ConnectError("certificate verify failed")
            err.__cause__ = ssl.SSLCertVerificationError(1, "certificate verify failed")
            raise err

        tls_client = httpx.Client(headers=main.HEADERS, transport=httpx.MockTransport(raise_tls))
        with (
            patch.object(main.httpx, "Client", return_value=tls_client),
            patch.object(main.time, "sleep") as tls_sleep,
        ):
            with self.assertRaises(httpx.ConnectError):
                main.fetch_all_properties("https://example.invalid/search?area=sendai")
        self.assertEqual(len(tls_requests), 1)
        tls_sleep.assert_not_called()

        # 不正URL
        with patch.object(main.time, "sleep") as invalid_url_sleep:
            with self.assertRaises(httpx.InvalidURL):
                main.fetch_all_properties("http://[::1")
        invalid_url_sleep.assert_not_called()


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
            with self.assertRaises(ReadTimeout), self.assertLogs(main.logger, level="ERROR") as logs:
                main.main()
            self.assertIn("失敗工程: Google Sheets同期 / 例外型: ReadTimeout", logs.output[0])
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

    def test_exhausted_503_retries_never_saves_snapshot_or_syncs(self):
        responses = [httpx.Response(503) for _ in range(4)]
        iterator = iter(responses)
        client = httpx.Client(transport=httpx.MockTransport(lambda _req: next(iterator)))

        with (
            TemporaryDirectory() as directory,
            patch.object(main, "SUUMO_DATA_DIR", Path(directory)),
            patch.object(main, "SPREADSHEET_ID", "test-id"),
            patch.object(main, "SUUMO_SEARCH_URL", "https://example.invalid/search?area=sendai"),
            patch.object(main, "SLACK_WEBHOOK_URL", ""),
            patch.object(main.httpx, "Client", return_value=client),
            patch.object(main.time, "sleep"),
            patch.object(main, "sync_with_spreadsheet") as sync,
            patch.object(sys, "argv", ["suumo-tracker"]),
        ):
            with self.assertRaises(httpx.HTTPStatusError):
                main.main()
            sync.assert_not_called()
            self.assertEqual(list(Path(directory).rglob("*.json")), [])

    def test_exhausted_read_timeouts_notify_without_saving_or_syncing_partial_data(self):
        pages: list[str] = []
        notifications: list[str] = []
        sensitive_detail = "test-credential-in-timeout-message"

        def crawl(request: httpx.Request) -> httpx.Response:
            page = request.url.params["page"]
            pages.append(page)
            if page == "1":
                return httpx.Response(200, text=search_page(2, "/one", next_page=True))
            raise httpx.ReadTimeout(sensitive_detail, request=request)

        def notify(request: httpx.Request) -> httpx.Response:
            notifications.append(json.loads(request.content)["text"])
            return httpx.Response(200)

        crawl_client = httpx.Client(transport=httpx.MockTransport(crawl))
        slack_client = httpx.Client(transport=httpx.MockTransport(notify))
        with (
            TemporaryDirectory() as directory,
            patch.object(main, "SUUMO_DATA_DIR", Path(directory)),
            patch.object(main, "SPREADSHEET_ID", "test-id"),
            patch.object(main, "SUUMO_SEARCH_URL", "https://example.invalid/search?area=sendai"),
            patch.object(main, "SLACK_WEBHOOK_URL", "https://example.invalid/slack-test-webhook"),
            patch.object(main.httpx, "Client", side_effect=[crawl_client, slack_client]),
            patch.object(main.time, "sleep") as sleep_mock,
            patch.object(main.random, "uniform", return_value=0.5),
            patch.object(main, "sync_with_spreadsheet") as sync,
            patch.object(sys, "argv", ["suumo-tracker"]),
            self.assertLogs(main.logger, level="WARNING") as logs,
        ):
            with self.assertRaises(httpx.ReadTimeout):
                main.main()
            sync.assert_not_called()
            self.assertEqual(list(Path(directory).rglob("*.json")), [])

        self.assertEqual(pages, ["1", "2", "2", "2", "2"])
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [2.5, 5.5, 10.5, 20.5])
        for attempt, log in enumerate(logs.output[:4], start=1):
            self.assertIn(f"2ページ目, 試行={attempt}/4回目, ReadTimeout", log)
        self.assertIn("リトライ上限に到達", logs.output[3])
        self.assertEqual(len(notifications), 1)
        self.assertIn("失敗工程: SUUMO取得\n例外型: ReadTimeout", notifications[0])
        self.assertNotIn(sensitive_detail, notifications[0])
        self.assertNotIn(sensitive_detail, "\n".join(logs.output))

    def test_exhausted_remote_protocol_errors_notify_without_saving_or_syncing_partial_data(self):
        pages: list[str] = []
        notifications: list[str] = []
        sensitive_detail = "test-secret-in-remote-protocol-error"
        webhook_url = "https://example.invalid/slack-secret-webhook"

        def crawl(request: httpx.Request) -> httpx.Response:
            page = request.url.params["page"]
            pages.append(page)
            if page == "1":
                return httpx.Response(200, text=search_page(2, "/one", next_page=True))
            raise httpx.RemoteProtocolError(sensitive_detail, request=request)

        def notify(request: httpx.Request) -> httpx.Response:
            notifications.append(json.loads(request.content)["text"])
            return httpx.Response(200)

        crawl_client = httpx.Client(transport=httpx.MockTransport(crawl))
        slack_client = httpx.Client(transport=httpx.MockTransport(notify))
        with (
            TemporaryDirectory() as directory,
            patch.object(main, "SUUMO_DATA_DIR", Path(directory)),
            patch.object(main, "SPREADSHEET_ID", "test-id"),
            patch.object(main, "SUUMO_SEARCH_URL", "https://example.invalid/search?area=sendai"),
            patch.object(main, "SLACK_WEBHOOK_URL", webhook_url),
            patch.object(main.httpx, "Client", side_effect=[crawl_client, slack_client]),
            patch.object(main.time, "sleep") as sleep_mock,
            patch.object(main.random, "uniform", return_value=0.5),
            patch.object(main, "sync_with_spreadsheet") as sync,
            patch.object(sys, "argv", ["suumo-tracker"]),
            self.assertLogs(main.logger, level="WARNING") as logs,
        ):
            with self.assertRaises(httpx.RemoteProtocolError):
                main.main()
            sync.assert_not_called()
            self.assertEqual(list(Path(directory).rglob("*.json")), [])

        self.assertEqual(pages, ["1", "2", "2", "2", "2"])
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [2.5, 5.5, 10.5, 20.5])
        for attempt, log in enumerate(logs.output[:4], start=1):
            self.assertIn(f"2ページ目, 試行={attempt}/4回目, RemoteProtocolError", log)
        self.assertIn("リトライ上限に到達", logs.output[3])
        self.assertEqual(len(notifications), 1)
        self.assertIn("失敗工程: SUUMO取得\n例外型: RemoteProtocolError", notifications[0])
        self.assertNotIn(sensitive_detail, notifications[0])
        self.assertNotIn(webhook_url, notifications[0])
        self.assertNotIn(sensitive_detail, "\n".join(logs.output))
        self.assertNotIn(webhook_url, "\n".join(logs.output))

    def test_cli_reports_slack_failure_without_exposing_the_webhook_url(self):
        webhook_url = "https://example.invalid/slack-test-webhook"
        notifications: list[str] = []
        result = {"ranked_items": [], "summary_url": "summary", "raw_url": "raw"}

        def notify(request: httpx.Request) -> httpx.Response:
            notifications.append(json.loads(request.content)["text"])
            return httpx.Response(403)

        transport = httpx.MockTransport(notify)
        with (
            TemporaryDirectory() as directory,
            patch.object(main, "SUUMO_DATA_DIR", Path(directory)),
            patch.object(main, "SPREADSHEET_ID", "test-id"),
            patch.object(main, "SLACK_WEBHOOK_URL", webhook_url),
            patch.object(main, "fetch_all_properties", return_value=[{"unique_id": "test"}]),
            patch.object(main, "sync_with_spreadsheet", return_value=result),
            patch.object(main.httpx, "HTTPTransport", return_value=transport),
            patch.object(sys, "argv", ["suumo-tracker"]),
            self.assertLogs(main.logger, level="ERROR") as logs,
        ):
            self.assertEqual(main.cli(), 1)

        self.assertEqual(len(notifications), 2)
        self.assertIn("失敗工程: Slackサマリー送信\n例外型: HTTPStatusError", notifications[1])
        self.assertIn("Slackエラー通知の送信に失敗しました (HTTPStatusError)", logs.output[1])
        self.assertNotIn(webhook_url, notifications[1])
        self.assertNotIn(webhook_url, "\n".join(logs.output))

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
