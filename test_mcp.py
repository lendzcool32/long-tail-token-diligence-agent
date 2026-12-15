"""Offline tests for the MCP stdio dispatcher. Run: python -m unittest -v"""

import unittest

from mcp_server import handle_message
from test_dashboard import fixture_report


def _fake_report(query, days):
    rep = fixture_report()
    rep["query"] = query
    return rep


class TestMcpDispatcher(unittest.TestCase):
    def test_initialize(self):
        resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": "2024-11-05"}})
        self.assertEqual(resp["result"]["serverInfo"]["name"], "token-due-diligence-agent")
        self.assertIn("tools", resp["result"]["capabilities"])

    def test_tools_list(self):
        resp = handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(names, ["analyze_token", "compare_tokens",
                                 "check_swap_price_guard", "wallet_check",
                                 "analyze_transaction", "ask_investigator"])

    def test_analyze_with_fake_builder(self):
        resp = handle_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "analyze_token", "arguments": {"query": "jupiter-exchange-solana"}}},
            build_fn=_fake_report,
        )
        result = resp["result"]
        self.assertFalse(result["isError"])
        self.assertIn("Jupiter", result["content"][0]["text"])
        self.assertEqual(result["structuredContent"]["score"], fixture_report()["score"])

    def test_analyze_missing_query_is_error(self):
        resp = handle_message(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "analyze_token", "arguments": {}}},
            build_fn=_fake_report,
        )
        self.assertEqual(resp["error"]["code"], -32602)

    def test_price_guard_tool(self):
        resp = handle_message(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "check_swap_price_guard",
                        "arguments": {"query": "x", "quoted_price_usd": 9.99, "trade_size_usd": 1000}}},
            build_fn=_fake_report,
        )
        self.assertEqual(resp["result"]["structuredContent"]["verdict"], "BLOCK")

    def test_wallet_tool(self):
        def fake_wallet(address, max_full):
            return {"address": address, "evaluated_count": 1,
                    "holdings": [{"mint": "M1", "symbol": "JUP", "ui_amount": 10.0,
                                  "evaluated": True, "score": 3, "band": "Low", "error": None}]}

        resp = handle_message(
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "wallet_check", "arguments": {"address": "A" * 44}}},
            wallet_fn=fake_wallet,
        )
        self.assertIn("JUP", resp["result"]["content"][0]["text"])

    def test_notification_no_response_and_unknown_tool(self):
        self.assertIsNone(handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        resp = handle_message({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                               "params": {"name": "nope", "arguments": {}}})
        self.assertTrue(resp["result"]["isError"])


    def test_compare_queries_string_rejected(self):
        resp = handle_message(
            {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
             "params": {"name": "compare_tokens", "arguments": {"queries": "sol,jup"}}},
            compare_fn=lambda q, d: [],
        )
        self.assertEqual(resp["error"]["code"], -32602)

    def test_days_clamped(self):
        seen = {}

        def fake_build(query, days):
            seen["days"] = days
            return _fake_report(query, days)

        handle_message(
            {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
             "params": {"name": "analyze_token", "arguments": {"query": "x", "days": 99999}}},
            build_fn=fake_build,
        )
        self.assertEqual(seen["days"], 90)

    def test_missing_method_with_id_is_error(self):
        resp = handle_message({"jsonrpc": "2.0", "id": 10})
        self.assertEqual(resp["error"]["code"], -32600)


    def test_days_fractional_and_nan_rejected(self):
        for bad in (7.9, float("nan")):
            resp = handle_message(
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call",
                 "params": {"name": "analyze_token", "arguments": {"query": "x", "days": bad}}},
                build_fn=_fake_report,
            )
            self.assertEqual(resp["error"]["code"], -32602)

    def test_quoted_nan_rejected(self):
        resp = handle_message(
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call",
             "params": {"name": "check_swap_price_guard",
                        "arguments": {"query": "x", "quoted_price_usd": float("nan")}}},
            build_fn=_fake_report,
        )
        self.assertEqual(resp["error"]["code"], -32602)


    def test_analyze_transaction_tool(self):
        def fake_tx(sig):
            return {"slot": 9, "blockTime": 1700000000,
                    "meta": {"fee": 5000, "feePayer": "Payer111", "err": None,
                             "preTokenBalances": [], "postTokenBalances": [], "innerInstructions": []},
                    "transaction": {"message": {"accountKeys": ["Payer111"], "instructions": []}}}

        resp = handle_message(
            {"jsonrpc": "2.0", "id": 13, "method": "tools/call",
             "params": {"name": "analyze_transaction", "arguments": {"signature": "x" * 88}}},
            tx_fn=fake_tx,
        )
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(resp["result"]["structuredContent"]["slot"], 9)

    def test_ask_investigator_tool(self):
        resp = handle_message(
            {"jsonrpc": "2.0", "id": 14, "method": "tools/call",
             "params": {"name": "ask_investigator",
                        "arguments": {"query": "x", "question": "Why is this dangerous?"}}},
            build_fn=_fake_report,
        )
        self.assertIn("Score", resp["result"]["content"][0]["text"])


    def test_days_nan_rejected(self):
        resp = handle_message(
            {"jsonrpc": "2.0", "id": 15, "method": "tools/call",
             "params": {"name": "analyze_token", "arguments": {"query": "x", "days": float("nan")}}},
            build_fn=_fake_report,
        )
        self.assertEqual(resp["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
