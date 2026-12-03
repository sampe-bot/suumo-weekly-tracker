from typing import Any, Dict, List


def deduplicate_and_rank(
    raw_items: List[Dict[str, Any]], prev_prices: Dict[str, float]
) -> List[Dict[str, Any]]:
    """同一住戸を最安値で名寄せし、前回価格との比較と坪単価ランキングを行う"""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for item in raw_items:
        grouped.setdefault(item["unique_id"], []).append(item)

    deduped: List[Dict[str, Any]] = []
    for uid, group in grouped.items():
        group.sort(key=lambda x: x["price_man"])
        rep = group[0].copy()
        rep["listing_count"] = len(group)

        if uid not in prev_prices:
            rep["status"] = "🆕 新着"
            rep["price_diff"] = 0.0
        else:
            diff = round(rep["price_man"] - prev_prices[uid], 1)
            rep["price_diff"] = diff
            if diff < 0:
                rep["status"] = "📉 値下げ"
            elif diff > 0:
                rep["status"] = "📈 値上げ"
            else:
                rep["status"] = "➖ 据置"

        deduped.append(rep)

    # 第1キー: 坪単価(昇順), 第2キー: 徒歩分数(昇順)
    deduped.sort(key=lambda x: (x["tsubo_price"], x["walk_min"]))

    for idx, item in enumerate(deduped, start=1):
        item["rank"] = idx

    return deduped
