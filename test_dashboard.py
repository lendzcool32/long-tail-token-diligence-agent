"""Offline tests for the HTML dashboard renderer. Run: python -m unittest -v"""

import unittest

from dashboard import render_dashboard, render_wallet_dashboard, sample_report, svg_price_chart


def fixture_report(**over):
    rep = {
        "query": "jupiter-exchange-solana",
        "days": 7,
        "snapshot": {"name": "Jupiter", "symbol": "JUP", "price_usd": 0.20,
                     "market_cap_usd": 670_000_000, "change_24h_pct": -0.2,
                     "coingecko_id": "jupiter-exchange-solana"},
        "chart": {"change_pct": -5.0, "series": [[1, 0.21], [2, 0.19], [3, 0.20]]},
        "mint": {"exists": True, "ui_supply": 6_861_485_326.0, "decimals": 6,
                 "mint_authority": None, "freeze_authority": None, "owner_program": "Tokenkeg"},
        "pools": [{"name": "JUP / SOL", "dex": "meteora", "reserve_usd": 1_377_736.0,
                   "volume24h_usd": 250_000.0, "price_usd": 0.2015, "is_base": True}],
        "pools_source": "test source",
        "total_pool_reserve_usd": 1_377_736.0,
        "comparables": [{"name": "BNB", "symbol": "BNB", "change_24h_pct": -0.55}],
        "narrative": ["Jupiter is tracking its category average over 24h."],
        "flags": [{"level": "low", "title": "90% below all-time high", "detail": "ATH $2.00 vs now $0.20"}],
        "score": 3, "band": "Low",
        "notes": [], "onchain_note": None,
        "sources": ["https://www.coingecko.com/en/coins/jupiter-exchange-solana"],
    }
    rep.update(over)
    return rep


class TestDashboard(unittest.TestCase):
    def test_renders_score_chart_pools_and_attribution(self):
        html_doc = render_dashboard(fixture_report())
        self.assertIn("Jupiter (JUP)", html_doc)
        self.assertIn("<polyline", html_doc)  # SVG chart present
        self.assertIn("JUP / SOL", html_doc)
        self.assertIn("meteora", html_doc)
        self.assertIn("Market data via", html_doc)
        self.assertIn("coingecko.com/en/api", html_doc)
        self.assertIn("not financial advice", html_doc)
        self.assertIn("class='gauge-score'>3</text>", html_doc)
        self.assertIn("hero", html_doc)
        self.assertIn("priceFill", html_doc)  # gradient area chart

    def test_escapes_malicious_token_name(self):
        rep = fixture_report()
        rep["snapshot"] = dict(rep["snapshot"], name="<script>alert(1)</script>", symbol="<x>")
        out = render_dashboard(rep)
        self.assertNotIn("<script>alert(1)</script>", out)
        self.assertIn("&lt;script&gt;", out)

    def test_deep_checks_card(self):
        rep = fixture_report()
        rep["mint"] = dict(rep["mint"], token_program="TokenzQd111",
                           extensions=[{"name": "permanentDelegate", "state": {"delegate": "Auth111"}}])
        rep["concentration"] = {"top1_pct": 5.0, "top5_pct": 20.0, "top10_pct": 30.0, "top20_pct": 40.0}
        rep["largest_accounts"] = [{"address": "Acct111", "ui_amount": 1000.0}]
        rep["creator"] = {"known": True, "deployer": "Deployer111", "deployer_tx_count_observed": 42, "capped": False}
        rep["metadata"] = {"exists": True, "pda": "PDA111", "is_mutable": True, "update_authority": "Upd111"}
        out = render_dashboard(rep)
        self.assertIn("Deep checks", out)
        self.assertIn("permanentDelegate", out)
        self.assertIn("Holder concentration", out)
        self.assertIn("Creator fingerprint", out)
        self.assertIn("Metaplex metadata", out)

    def test_sample_report_renders_labelled(self):
        out = render_dashboard(sample_report())
        self.assertIn("SAMPLE", out)
        self.assertIn("Jupiter (SAMPLE)", out)

    def test_price_guard_card(self):
        rep = fixture_report()
        rep["price_guard"] = {"verdict": "BLOCK", "deviation_pct": 20.0, "estimated_impact_pct": 16.7,
                              "max_safe_trade_usd": 1500.0, "deepest_pool_reserve_usd": 50000.0,
                              "quoted_usd": 0.24, "trade_size_usd": 10000, "reasons": ["quote deviates 20%"]}
        out = render_dashboard(rep)
        self.assertIn("Swap price-guard", out)
        self.assertIn("BLOCK", out)
        self.assertIn("quoted_price", out)

    def test_wallet_dashboard(self):
        out = render_wallet_dashboard({
            "address": "Wallet111",
            "evaluated_count": 1,
            "holdings": [{"mint": "Mint111", "ui_amount": 10.0, "symbol": "JUP", "name": "Jupiter",
                          "price_usd": 0.2, "evaluated": True, "score": 13, "band": "Low", "error": None}],
        })
        self.assertIn("Wallet holdings risk check", out)
        self.assertIn("/report?q=Mint111", out)

    def test_checking_overlay_present(self):
        out = render_dashboard(fixture_report())
        self.assertIn('id="checking"', out)
        self.assertIn("Checking token", out)

    def test_unknown_authorities_rendered_honestly(self):
        rep = fixture_report()
        rep["mint"] = {"exists": True, "ui_supply": 1000.0, "decimals": 6,
                       "mint_authority": None, "freeze_authority": None,
                       "authorities_unknown": True, "owner_program": "Tokenkeg", "extensions": []}
        out = render_dashboard(rep)
        self.assertIn("unknown (not read)", out)

    def test_sell_sim_unavailable_visible_and_gt_blanks_suppressed(self):
        rep = fixture_report()
        rep["sell_simulation"] = {"status": "unavailable", "note": "Jupiter unreachable (tunnel)"}
        rep["gt_info"] = {"gt_score": None, "is_honeypot": None,
                          "developer_holding_percentage": None, "holders": None, "source": "x"}
        out = render_dashboard(rep)
        self.assertIn("Sell simulation — unavailable", out)
        self.assertNotIn("GeckoTerminal intel</h3>", out)

    def test_sidebar_toolkit_present(self):
        rep = fixture_report()
        rep["creator"] = {"known": True, "deployer": "Deployer111", "deployer_tx_count_observed": 3}
        rep["wallet_clusters"] = {"clusters": [], "insider_share_pct": 0.0, "linked_to_deployer": []}
        out = render_dashboard(rep)
        self.assertIn("Safety toolkit", out)
        self.assertIn('action="/wallet"', out)
        self.assertIn('action="/compare"', out)
        self.assertIn('action="/tx"', out)
        self.assertIn("Wallet relationships", out)
        self.assertIn("Ask investigator", out)

    def test_svg_chart_needs_two_points(self):
        self.assertIn("No chart series", svg_price_chart([[1, 1.0]]))
        self.assertIn("<polyline", svg_price_chart([[1, 1.0], [2, 2.0], [3, 1.5]]))


if __name__ == "__main__":
    unittest.main()
