import unittest
from unittest.mock import patch

from suumo_weekly_tracker import main


def make_item(
    *,
    rank: int,
    name: str,
    status: str,
    price_man: float,
    price_diff: float = 0.0,
    tsubo_price: float = 200.0,
    area_m2: float = 82.0,
    layout: str = "3LDK",
    walk_min: int = 5,
    built_date: str = "2020年3月",
    url: str | None = None,
) -> dict:
    return {
        "rank": rank,
        "name": name,
        "status": status,
        "price_man": price_man,
        "price_diff": price_diff,
        "tsubo_price": tsubo_price,
        "area_m2": area_m2,
        "layout": layout,
        "walk_min": walk_min,
        "built_date": built_date,
        "url": url or f"https://example.invalid/property/{rank}",
    }


def extract_section(message: str, heading: str) -> str:
    start = message.index(heading)
    rest = message[start:]
    return rest.split("\n\n", 1)[0]


class SlackNotificationTests(unittest.TestCase):
    def render_notification(self, ranked_items: list[dict], *, total_raw: int = 10) -> str:
        result = {
            "ranked_items": ranked_items,
            "summary_url": "https://example.invalid/sheets/summary",
            "raw_url": "https://example.invalid/sheets/raw",
        }
        with (
            patch.object(main, "SLACK_WEBHOOK_URL", "https://example.invalid/webhook"),
            patch.object(main, "post_slack_message") as post_mock,
        ):
            main.send_slack_notification("2026-12-21", total_raw, result)

        post_mock.assert_called_once()
        webhook_url, text = post_mock.call_args.args
        self.assertEqual(webhook_url, "https://example.invalid/webhook")
        return text

    def test_single_price_increase_displays_expected_details(self):
        items = [
            make_item(
                rank=1,
                name="サンプルマンション",
                status="📈 値上げ",
                price_man=5180.0,
                price_diff=200.0,
                tsubo_price=213.0,
                url="https://example.invalid/property/sample",
            )
        ]
        text = self.render_notification(items, total_raw=3)

        section = extract_section(text, "*📈 前回更新からの値上げ物件 (1件)*")
        self.assertEqual(
            section,
            "*📈 前回更新からの値上げ物件 (1件)*\n"
            "• <https://example.invalid/property/sample|サンプルマンション>："
            "4,980万円 → *5,180万円* (*+200万* / 坪 213.0万)",
        )

    def test_zero_price_increases_displays_none(self):
        items = [
            make_item(
                rank=1,
                name="据置マンション",
                status="➖ 据置",
                price_man=4800.0,
                price_diff=0.0,
                tsubo_price=190.0,
            )
        ]
        text = self.render_notification(items, total_raw=1)

        section = extract_section(text, "*📈 前回更新からの値上げ物件 (0件)*")
        self.assertEqual(
            section,
            "*📈 前回更新からの値上げ物件 (0件)*\n• なし",
        )

    def test_six_or_more_price_increases_shows_top_five_in_ranking_order_and_remainder(self):
        items = [
            make_item(
                rank=i,
                name=f"値上げマンション{i}",
                status="📈 値上げ",
                price_man=5000.0 + i * 100.0,
                price_diff=100.0,
                tsubo_price=200.0 + i,
            )
            for i in range(1, 8)
        ]
        text = self.render_notification(items, total_raw=12)

        section = extract_section(text, "*📈 前回更新からの値上げ物件 (7件)*")
        lines = section.splitlines()
        self.assertEqual(len(lines), 7)  # 見出し + 5件 + 残件数行
        self.assertEqual(lines[0], "*📈 前回更新からの値上げ物件 (7件)*")
        for i in range(1, 6):
            self.assertIn(f"<https://example.invalid/property/{i}|値上げマンション{i}>", lines[i])
        self.assertEqual(lines[6], "  _他 2件はシート参照_")
        self.assertNotIn("値上げマンション6", section)
        self.assertNotIn("値上げマンション7", section)

    def test_mixed_statuses_keep_each_section_top5_and_sheet_links_intact(self):
        items = [
            make_item(
                rank=1,
                name="新着マンションA",
                status="🆕 新着",
                price_man=4500.0,
                tsubo_price=180.0,
            ),
            make_item(
                rank=2,
                name="値下げマンションB",
                status="📉 値下げ",
                price_man=4700.0,
                price_diff=-150.0,
                tsubo_price=185.0,
            ),
            make_item(
                rank=3,
                name="据置マンションC",
                status="➖ 据置",
                price_man=4900.0,
                price_diff=0.0,
                tsubo_price=190.0,
            ),
            make_item(
                rank=4,
                name="値上げマンションD",
                status="📈 値上げ",
                price_man=5200.0,
                price_diff=300.0,
                tsubo_price=195.0,
            ),
            make_item(
                rank=5,
                name="据置マンションE",
                status="➖ 据置",
                price_man=5300.0,
                price_diff=0.0,
                tsubo_price=200.0,
            ),
            make_item(
                rank=6,
                name="据置マンションF",
                status="➖ 据置",
                price_man=5400.0,
                price_diff=0.0,
                tsubo_price=205.0,
            ),
        ]
        text = self.render_notification(items, total_raw=9)

        new_pos = text.index("*🆕 前回更新からの新着物件 (1件)*")
        down_pos = text.index("*📉 前回更新からの値下げ物件 (1件)*")
        up_pos = text.index("*📈 前回更新からの値上げ物件 (1件)*")
        top5_pos = text.index("*🏆 坪単価ランキング TOP5*")
        links_pos = text.index("📊 <https://example.invalid/sheets/summary|*最新ランキングシートを開く*>")
        self.assertLess(new_pos, down_pos)
        self.assertLess(down_pos, up_pos)
        self.assertLess(up_pos, top5_pos)
        self.assertLess(top5_pos, links_pos)

        new_section = extract_section(text, "*🆕 前回更新からの新着物件 (1件)*")
        self.assertIn("新着マンションA", new_section)
        self.assertNotIn("値下げマンションB", new_section)
        self.assertNotIn("値上げマンションD", new_section)

        down_section = extract_section(text, "*📉 前回更新からの値下げ物件 (1件)*")
        self.assertIn("値下げマンションB", down_section)
        self.assertIn("4,850万円 → *4,700万円* (*-150万* / 坪 185.0万)", down_section)
        self.assertNotIn("値上げマンションD", down_section)

        up_section = extract_section(text, "*📈 前回更新からの値上げ物件 (1件)*")
        self.assertIn("値上げマンションD", up_section)
        self.assertIn("4,900万円 → *5,200万円* (*+300万* / 坪 195.0万)", up_section)
        self.assertNotIn("値下げマンションB", up_section)
        self.assertNotIn("据置マンションC", up_section)

        top5_section = extract_section(text, "*🏆 坪単価ランキング TOP5*")
        for expected in ("1位", "2位", "3位", "4位", "5位"):
            self.assertIn(expected, top5_section)
        self.assertNotIn("6位", top5_section)

        self.assertIn("🗂️ <https://example.invalid/sheets/raw|*Raw履歴シートを開く*>", text)


if __name__ == "__main__":
    unittest.main()
