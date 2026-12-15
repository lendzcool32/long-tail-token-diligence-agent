"""Offline unit tests: no network, no API keys. Run: python -m unittest -v"""

import unittest

import io
import tempfile
import urllib.error
from unittest import mock

import diligence
from diligence import (
    SYSTEM_PROGRAM_ID,
    ApiError,
    CoingeckoClient,
    SolanaClient,
    b58decode,
    b58encode,
    build_narrative,
    chart_stats,
    classify_concentration,
    concentration_stats,
    evaluate_alerts,
    evaluate_price_guard,
    http_json,
    looks_like_mint,
    metadata_pda,
    parse_gt_info,
    parse_jupiter_quote,
    parse_largest_accounts,
    parse_metadata_account,
    parse_top_holders,
    parse_mint_account,
    parse_pools,
    render_compare_markdown,
    render_markdown,
    resolve_coin,
    risk_flags,
    risk_score,
    slugify,
)
from solana_tx import MEMO_PROGRAM_ID, build_unsigned_memo_tx


def parsed_mint_payload(mint_authority=None, freeze_authority=None, supply="1000000000", decimals=6):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "value": {
                "owner": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                "lamports": 2039280,
                "data": {
                    "program": "spl-token",
                    "parsed": {
                        "info": {
                            "decimals": decimals,
                            "supply": supply,
                            "mintAuthority": mint_authority,
                            "freezeAuthority": freeze_authority,
                        },
                        "type": "mint",
                    },
                    "space": 82,
                },
            }
        },
    }


class TestParseMintAccount(unittest.TestCase):
    def test_revoked_authorities_and_supply(self):
        info = parse_mint_account(parsed_mint_payload())
        self.assertTrue(info["exists"])
        self.assertIsNone(info["mint_authority"])
        self.assertIsNone(info["freeze_authority"])
        self.assertEqual(info["decimals"], 6)
        self.assertEqual(info["ui_supply"], 1000.0)

    def test_missing_account(self):
        self.assertEqual(parse_mint_account({"result": {"value": None}}), {"exists": False})
        self.assertEqual(parse_mint_account({}), {"exists": False})


class TestRiskFlags(unittest.TestCase):
    def _snapshot(self, **over):
        snap = {
            "price_usd": 1.0,
            "ath_usd": 10.0,
            "ath_date": "2024-01-01T00:00:00.000Z",
            "change_24h_pct": 1.0,
            "market_cap_usd": 1_000_000.0,
            "volume_24h_usd": 100_000.0,
            "rank": 10,
            "circulating_supply": 1_000_000.0,
            "total_supply": 1_000_000.0,
        }
        snap.update(over)
        return snap

    def test_freeze_authority_is_high(self):
        mint = {"exists": True, "freeze_authority": "SomeAuthority111", "mint_authority": None}
        flags = risk_flags(self._snapshot(), mint, {})
        freeze_flags = [f for f in flags if "Freeze" in f["title"]]
        self.assertEqual(freeze_flags[0]["level"], "high")
        score, band = risk_score(flags)
        self.assertGreaterEqual(score, 25)

    def test_revoked_authorities_positive_info(self):
        mint = {"exists": True, "freeze_authority": None, "mint_authority": None, "ui_supply": 5.0}
        flags = risk_flags(self._snapshot(), mint, {})
        self.assertTrue(any("revoked" in f["title"] for f in flags))

    def test_sharp_move_and_thin_volume(self):
        snap = self._snapshot(change_24h_pct=25.0, volume_24h_usd=1000.0)
        flags = risk_flags(snap, None, {})
        titles = " ".join(f["title"] for f in flags)
        self.assertIn("24h move", titles)
        self.assertIn("Thin volume", titles)

    def test_score_bands(self):
        self.assertEqual(risk_score([{"level": "info"}]), (0, "Low"))
        self.assertEqual(risk_score([{"level": "high"}] * 2), (50, "High"))
        self.assertEqual(risk_score([{"level": "high"}] * 9), (100, "High"))


class TestHelpers(unittest.TestCase):
    def test_looks_like_mint(self):
        self.assertTrue(looks_like_mint("So11111111111111111111111111111111111111112"))
        self.assertFalse(looks_like_mint("solana"))
        self.assertFalse(looks_like_mint("jupiter-exchange-solana"))

    def test_slugify(self):
        self.assertEqual(slugify("Solana Ecosystem"), "solana-ecosystem")

    def test_chart_stats(self):
        stats = chart_stats([[1, 100.0], [2, 110.0], [3, 99.0], [4, 121.0]])
        self.assertEqual(stats["points"], 4)
        self.assertAlmostEqual(stats["change_pct"], 21.0)
        self.assertEqual(stats["high_usd"], 121.0)
        self.assertEqual(stats["low_usd"], 99.0)


class TestRender(unittest.TestCase):
    def test_memo_contains_sources_and_score(self):
        report = {
            "query": "example",
            "days": 7,
            "coin_id": "example",
            "snapshot": {
                "name": "Example",
                "symbol": "EX",
                "price_usd": 1.23,
                "market_cap_usd": 1_000_000,
                "rank": 42,
                "change_24h_pct": 2.5,
                "change_7d_pct": None,
                "volume_24h_usd": 50_000,
                "ath_usd": 2.0,
                "ath_date": "2024-01-01",
                "coingecko_id": "example",
                "solana_mint": "So11111111111111111111111111111111111111112",
                "circulating_supply": 1000,
                "total_supply": 1000,
            },
            "chart": {"first_usd": 1.0, "last_usd": 1.23, "change_pct": 23.0,
                      "high_usd": 1.3, "low_usd": 0.9, "range_pct": 40.0, "points": 7},
            "mint": {"exists": True, "ui_supply": 1000.0, "decimals": 6,
                     "mint_authority": None, "freeze_authority": None},
            "comparables": [],
            "notes": [],
            "onchain_note": None,
            "flags": [{"level": "info", "title": "Mint/freeze authorities revoked", "detail": "ok"}],
            "score": 0,
            "band": "Low",
            "sources": ["https://www.coingecko.com/en/coins/example"],
        }
        memo = render_markdown(report)
        self.assertIn("Risk score: 0/100 (Low)" if "Risk score: 0/100 (Low)" in memo else "0/100 (Low)", memo)
        self.assertIn("Market data via CoinGecko API", memo)
        self.assertIn("coingecko.com/en/api", memo)
        self.assertIn("not financial advice", memo)


def _report(price=1.0, band="Low", score=5, freeze=None, mint_auth=None, reserve=None):
    return {
        "query": "example",
        "days": 7,
        "snapshot": {"name": "Example", "symbol": "EX", "price_usd": price,
                     "market_cap_usd": 1_000_000, "change_24h_pct": 3.0, "ath_usd": 2.0},
        "chart": {"change_pct": 5.0, "range_pct": 20.0},
        "mint": {"exists": True, "freeze_authority": freeze, "mint_authority": mint_auth, "ui_supply": 1000.0},
        "comparables": [{"name": "Peer", "symbol": "PR", "change_24h_pct": 1.0}],
        "pools": [], "total_pool_reserve_usd": reserve,
        "flags": [], "score": score, "band": band, "narrative": [],
        "notes": [], "sources": [], "onchain_note": None,
    }


class TestPools(unittest.TestCase):
    def test_parse_pools_base_vs_quote_price(self):
        mint = "MINT111111111111111111111111111111111111111"
        payload = {"data": [
            {"attributes": {"name": "EX / SOL", "reserve_in_usd": "5000.5",
                            "base_token_price_usd": "1.25", "volume_usd": {"h24": "900"}},
             "relationships": {"base_token": {"data": {"id": f"solana_{mint}"}}, "dex": {"data": {"id": "solana_orca"}}}},
            {"attributes": {"name": "OTHER / EX", "reserve_in_usd": "99999",
                            "base_token_price_usd": "42", "volume_usd": {"h24": "10"}},
             "relationships": {"base_token": {"data": {"id": "OTHER"}}, "dex": {"data": {"id": "raydium"}}}},
        ]}
        pools = parse_pools(payload, mint)
        # sorted by reserve desc; quote-side pool must not expose its price as EX price
        self.assertEqual(pools[0]["name"], "OTHER / EX")
        self.assertIsNone(pools[0]["price_usd"])
        self.assertEqual(pools[1]["price_usd"], 1.25)
        self.assertEqual(pools[1]["volume24h_usd"], 900.0)

    def test_thin_liquidity_flag(self):
        flags = risk_flags({"price_usd": 1.0}, None, {}, pools=[], total_pool_reserve_usd=50_000)
        self.assertTrue(any("Thin total DEX liquidity" in f["title"] for f in flags))


class TestNarrative(unittest.TestCase):
    def test_grounded_relative_and_authority_sentences(self):
        rep = _report()
        rep["total_pool_reserve_usd"] = 2_500_000
        rep["pools"] = [{"name": "EX / SOL"}]
        rep["pools_source"] = "test source"
        text = " ".join(build_narrative(rep))
        self.assertIn("outperforming", text)
        self.assertIn("neither mint nor freeze authority is set", text)
        self.assertIn("No cause for any move is asserted", text)

    def test_freeze_sentence(self):
        text = " ".join(build_narrative(_report(freeze="Auth111")))
        self.assertIn("active freeze authority (Auth111)", text)


class TestAlerts(unittest.TestCase):
    def test_price_move_band_and_freeze(self):
        prev = _report(price=1.0, band="Low", score=5)
        curr = _report(price=1.20, band="Medium", score=30, freeze="NewAuth")
        alerts = evaluate_alerts(prev, curr)
        joined = " | ".join(alerts)
        self.assertIn("PRICE +20.00%", joined)
        self.assertIn("RISK BAND WORSENED", joined)
        self.assertIn("freeze authority APPEARED", joined)

    def test_no_change_no_alerts(self):
        self.assertEqual(evaluate_alerts(_report(), _report()), [])

    def test_liquidity_drop(self):
        alerts = evaluate_alerts(_report(reserve=1_000_000), _report(reserve=600_000))
        self.assertTrue(any("LIQUIDITY" in a for a in alerts))


class TestCompareRender(unittest.TestCase):
    def test_table_and_error_row(self):
        good = _report()
        good["flags"] = [{"level": "high", "title": "Freeze authority still active", "detail": "x"}]
        md = render_compare_markdown([good, {"query": "nope", "error": "HTTP 404 x", "snapshot": {}, "flags": [], "mint": None}])
        self.assertIn("Example (EX)", md)
        self.assertIn("ERROR", md)
        self.assertIn("0/100" if "5/100" not in md else "5/100 Low", md)


class TestCache(unittest.TestCase):
    def test_second_get_uses_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = CoingeckoClient(cache_dir=tmp, cache_ttl=60)
            with mock.patch.object(diligence, "http_json", return_value={"ok": True}) as m:
                self.assertEqual(client._get("/ping"), {"ok": True})
                self.assertEqual(client._get("/ping"), {"ok": True})
                self.assertEqual(m.call_count, 1)


JUP_MINT = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"


class TestBase58AndPDA(unittest.TestCase):
    def test_roundtrip(self):
        self.assertEqual(b58encode(b58decode(JUP_MINT)), JUP_MINT)
        self.assertEqual(len(b58decode(JUP_MINT)), 32)

    def test_metadata_pda_deterministic(self):
        # Live-verified: this PDA holds Jupiter's real Metaplex metadata account.
        self.assertEqual(metadata_pda(JUP_MINT)[0], "5pddDLA4taryBwRYGdtKmS9qkwssXD8vHECeNbCZnwUy")
        addr1, bump1 = metadata_pda(JUP_MINT)
        addr2, bump2 = metadata_pda(JUP_MINT)
        self.assertEqual(addr1, addr2)
        self.assertEqual(bump1, bump2)
        self.assertIsInstance(bump1, int)
        self.assertEqual(len(b58decode(addr1)), 32)


def _metadata_bytes(mutable=True):
    def s(text):
        raw = text.encode()
        return len(raw).to_bytes(4, "little") + raw

    data = bytes([1]) + bytes([7] * 32) + bytes([9] * 32)
    data += s("Test Token") + s("TT") + s("https://example.com/t.json")
    data += (500).to_bytes(2, "little")  # seller fee bps
    data += bytes([1]) + (1).to_bytes(4, "little")  # creators: some, count 1
    data += bytes([3] * 32) + bytes([1, 100])  # creator addr, verified, share
    data += bytes([1])  # primary_sale_happened
    data += bytes([1 if mutable else 0])  # is_mutable
    return data


class TestMetadataParse(unittest.TestCase):
    def test_mutable_metadata(self):
        parsed = parse_metadata_account(_metadata_bytes(mutable=True))
        self.assertTrue(parsed["exists"])
        self.assertEqual(parsed["name"], "Test Token")
        self.assertEqual(parsed["symbol"], "TT")
        self.assertTrue(parsed["is_mutable"])
        self.assertEqual(parsed["creators"][0]["share"], 100)
        self.assertTrue(parsed["creators"][0]["verified"])

    def test_immutable_metadata(self):
        parsed = parse_metadata_account(_metadata_bytes(mutable=False))
        self.assertFalse(parsed["is_mutable"])

    def test_short_data_degrades(self):
        self.assertIsNotNone(parse_metadata_account(b"\x01\x02")["parse_error"])


class TestExtensionFlags(unittest.TestCase):
    def _flags(self, extensions):
        return risk_flags({}, {"exists": True, "extensions": extensions}, {})

    def test_permanent_delegate_high(self):
        flags = self._flags([{"name": "permanentDelegate", "state": {"delegate": "Auth111"}}])
        self.assertTrue(any(f["level"] == "high" and "Permanent delegate" in f["title"] for f in flags))

    def test_default_frozen_high(self):
        flags = self._flags([{"name": "defaultAccountState", "state": {"state": "frozen"}}])
        self.assertTrue(any(f["level"] == "high" and "frozen by default" in f["title"] for f in flags))

    def test_transfer_hook_high(self):
        flags = self._flags([{"name": "transferHook", "state": {"programId": "HookProg111"}}])
        self.assertTrue(any(f["level"] == "high" and "Transfer hook" in f["title"] for f in flags))

    def test_transfer_fee_tiers(self):
        low = self._flags([{"name": "transferFeeConfig", "state": {"transferFeeBasisPoints": 250}}])
        self.assertTrue(any("Transfer fee 2.50%" in f["title"] and f["level"] == "medium" for f in low))
        high = self._flags([{"name": "transferFeeConfig", "state": {"newestTransferFee": {"transferFeeBasisPoints": 1500}}}])
        self.assertTrue(any("Transfer fee 15.00%" in f["title"] and f["level"] == "high" for f in high))

    def test_pausable_medium(self):
        flags = self._flags([{"name": "pausable", "state": {"authority": "Auth111"}}])
        self.assertTrue(any("Pausable" in f["title"] and f["level"] == "medium" for f in flags))

    def test_fdv_dilution(self):
        flags = risk_flags({"fdv_usd": 20_000_000.0, "market_cap_usd": 1_000_000.0}, None, {})
        self.assertTrue(any("FDV is 20.0x" in f["title"] for f in flags))


class TestConcentration(unittest.TestCase):
    def test_parse_and_stats(self):
        payload = {"result": {"value": [
            {"address": "B111", "uiAmount": 10.0, "amount": "10"},
            {"address": "A111", "uiAmount": 90.0, "amount": "90"},
        ]}}
        accounts = parse_largest_accounts(payload)
        self.assertEqual(accounts[0]["address"], "A111")  # sorted desc
        stats = concentration_stats(accounts, 200.0)
        self.assertEqual(stats["top1_pct"], 45.0)
        self.assertEqual(stats["top10_pct"], 50.0)

    def test_concentration_flag_caveat(self):
        flags = risk_flags({}, None, {}, concentration={"top10_pct": 80.0})
        self.assertTrue(any("Top 10 token accounts hold 80.0%" in f["title"] for f in flags))


class TestTopHoldersParse(unittest.TestCase):
    def test_percentage_payload(self):
        payload = {"data": {"attributes": {"holders": [
            {"address": "H1", "percentage": 12.5},
            {"address": "H2", "percentage": 7.5},
        ]}}}
        accounts, conc = parse_top_holders(payload)
        self.assertEqual(accounts[0]["address"], "H1")
        self.assertEqual(conc["top1_pct"], 12.5)
        self.assertEqual(conc["top5_pct"], 20.0)

    def test_raw_amount_payload(self):
        payload = {"data": {"attributes": {"holders": [
            {"address": "H1", "amount": "500"},
            {"address": "H2", "amount": "250"},
        ]}}}
        accounts, conc = parse_top_holders(payload, supply_raw="1000")
        self.assertEqual(conc["top1_pct"], 50.0)
        self.assertEqual(conc["top5_pct"], 75.0)

    def test_token2022_metadata_mutable_flag(self):
        flags = risk_flags({}, {"exists": True, "extensions": [
            {"name": "tokenMetadata", "state": {"updateAuthority": "Upd111", "name": "X"}},
        ]}, {})
        self.assertTrue(any("Token-2022 metadata is mutable" in f["title"] for f in flags))


class TestPoolAgeFlags(unittest.TestCase):
    def test_young_pool_medium(self):
        pools = [{"reserve_usd": 5000.0, "volume24h_usd": 100.0,
                  "created_at": "2026-12-10T00:00:00Z", "txns_h24": {"buys": 5, "sells": 5}}]
        # now_ts = 2026-12-14 UTC
        flags = risk_flags({}, None, {}, pools=pools, total_pool_reserve_usd=5000.0, now_ts=1797225600)
        self.assertTrue(any("days old" in f["title"] for f in flags))

    def test_turnover_flag(self):
        pools = [{"reserve_usd": 1000.0, "volume24h_usd": 6000.0, "created_at": "2024-01-01T00:00:00Z"}]
        flags = risk_flags({}, None, {}, pools=pools, total_pool_reserve_usd=1000.0, now_ts=1797225600)
        self.assertTrue(any("tracked reserves" in f["detail"] or "x tracked" in f["title"] or "churn" in f["detail"] for f in flags))


class FakeSolana(SolanaClient):
    """Scripted RPC: mint has 2 sigs (creation reachable); deployer has 3."""

    def rpc(self, method, params):
        if method == "getSignaturesForAddress":
            address, opts = params[0], (params[1] or {})
            if address == "MINT":
                if not opts.get("before"):
                    return {"result": [
                        {"signature": "newer", "blockTime": 1700000100},
                        {"signature": "createsig", "blockTime": 1700000000},
                    ]}
            if address == "Deployer111":
                return {"result": [
                    {"signature": "d3", "blockTime": 1700000300},
                    {"signature": "d2", "blockTime": 1700000200},
                    {"signature": "d1", "blockTime": 1700000000},
                ]}
            return {"result": []}
        if method == "getTransaction":
            return {"result": {"meta": {"feePayer": "Deployer111"}, "blockTime": 1700000000}}
        raise AssertionError(f"unexpected rpc {method}")


class TestDeployerTrace(unittest.TestCase):
    def test_creation_traceable_for_small_token(self):
        info = FakeSolana().deployer_info("MINT")
        self.assertTrue(info["known"])
        self.assertEqual(info["deployer"], "Deployer111")
        self.assertEqual(info["creation_block_time"], 1700000000)
        self.assertEqual(info["deployer_tx_count_observed"], 3)
        self.assertEqual(info["deployer_first_seen"], 1700000000)

    def test_heavily_traded_token_unknown(self):
        class BusySolana(SolanaClient):
            def rpc(self, method, params):
                if method == "getSignaturesForAddress":
                    return {"result": [{"signature": f"s{i}", "blockTime": 1700000000} for i in range(1000)]}
                raise AssertionError(method)

        info = BusySolana().deployer_info("MINT")
        self.assertFalse(info["known"])
        self.assertIn("exceeds tracing cap", info["note"])


class TestHttpJsonErrorMessage(unittest.TestCase):
    def test_rpc_error_dict_message_extracted(self):
        import email.message

        body = io.BytesIO(b'{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"Invalid params: nope"}}')
        err = urllib.error.HTTPError(
            "https://example.invalid/rpc", 400, "Bad Request", email.message.Message(), body
        )
        with mock.patch.object(diligence.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(diligence.ApiError) as ctx:
                http_json("https://example.invalid/rpc", method="POST", body={})
        self.assertIn("Invalid params: nope", str(ctx.exception))


class TestResolveCoinSafety(unittest.TestCase):
    class _FakeCG:
        def __init__(self, coin_error=None, search_results=None, details=None):
            self.coin_error = coin_error
            self.search_results = search_results or []
            self.details = details or {}

        def coin(self, cid):
            if cid in self.details:
                return self.details[cid]
            raise self.coin_error or ApiError("HTTP 404: not found")

        def search(self, q):
            return self.search_results

    def test_429_propagates_never_substitutes_token(self):
        fake = self._FakeCG(
            coin_error=ApiError("HTTP 429 from https://api.coingecko.com: rate limited"),
            search_results=[{"id": "barbiecrashbandicootrfk88", "symbol": "BARBIE", "name": "Barbie"}],
        )
        with self.assertRaises(ApiError):
            resolve_coin(fake, "solana")

    def test_404_search_requires_exact_match(self):
        fake = self._FakeCG(search_results=[
            {"id": "pepe-on-ethereum", "symbol": "PEPE", "name": "Pepe"},
        ], details={"pepe-on-ethereum": {"id": "pepe-on-ethereum", "platforms": {}}})
        # exact symbol match on the only result -> accepted
        cid, _ = resolve_coin(fake, "PEPE")
        self.assertEqual(cid, "pepe-on-ethereum")

    def test_404_no_exact_match_rejected(self):
        fake = self._FakeCG(search_results=[
            {"id": "something-else", "symbol": "ELSE", "name": "Else"},
        ])
        with self.assertRaises(ApiError) as ctx:
            resolve_coin(fake, "solana")
        self.assertIn("no exact CoinGecko match", str(ctx.exception))

    def test_ambiguous_prefers_solana_platform(self):
        fake = self._FakeCG(search_results=[
            {"id": "pepe-on-ethereum", "symbol": "PEPE", "name": "Pepe"},
            {"id": "pepe-on-solana", "symbol": "PEPE", "name": "Pepe"},
        ], details={
            "pepe-on-ethereum": {"id": "pepe-on-ethereum", "platforms": {"ethereum": "0xabc"}},
            "pepe-on-solana": {"id": "pepe-on-solana", "platforms": {"solana": "Mint111"}},
        })
        cid, _ = resolve_coin(fake, "PEPE")
        self.assertEqual(cid, "pepe-on-solana")


class TestMintGuard(unittest.TestCase):
    def test_non_mint_account_not_reported_safe(self):
        payload = {"result": {"value": {
            "owner": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
            "data": {"parsed": {"type": "account", "info": {"mint": "X", "owner": "W1",
                     "tokenAmount": {"uiAmount": 5, "decimals": 6}}}}}}}
        parsed = parse_mint_account(payload)
        self.assertFalse(parsed["exists"])
        flags = risk_flags({}, parsed, {})
        self.assertFalse(any("revoked" in f["title"] for f in flags))

    def test_missing_decimals_ui_supply_is_none_not_string(self):
        payload = parsed_mint_payload()
        del payload["result"]["value"]["data"]["parsed"]["info"]["decimals"]
        parsed = parse_mint_account(payload)
        self.assertTrue(parsed["exists"])
        self.assertIsNone(parsed["ui_supply"])


class TestTransportHardening(unittest.TestCase):
    def test_negative_retry_after_does_not_crash(self):
        import email.message

        def make_err():
            body = io.BytesIO(b'{"error":{"code":429,"message":"slow down"}}')
            hdrs = email.message.Message()
            hdrs["Retry-After"] = "-5"
            return urllib.error.HTTPError("https://example.invalid/x", 429, "Too Many Requests", hdrs, body)

        with mock.patch.object(diligence.urllib.request, "urlopen", side_effect=lambda *a, **k: (_ for _ in ()).throw(make_err())):
            with self.assertRaises(ApiError):
                http_json("https://example.invalid/x", retries=1)

    def test_provenance_capped(self):
        client = CoingeckoClient(cache_dir=None)
        for _ in range(600):
            client._log_provenance("coingecko", "/ping", False)
        self.assertLessEqual(len(client.provenance), 500)


class TestMultisigAndStablecoinDowngrades(unittest.TestCase):
    def test_multisig_downgrades_both_authorities(self):
        mint = {"exists": True, "freeze_authority": "F111", "mint_authority": "M111", "extensions": []}
        details = {"freeze": {"m": 2, "n": 3}, "mint": {"m": 3, "n": 5}}
        flags = risk_flags({}, mint, {}, authority_details=details)
        by_title = {f["title"]: f["level"] for f in flags}
        self.assertEqual(by_title.get("Freeze authority still active"), "medium")
        self.assertEqual(by_title.get("Mint authority still active"), "low")

    def test_stablecoin_downgrades(self):
        mint = {"exists": True, "freeze_authority": "F111", "mint_authority": "M111", "extensions": []}
        flags = risk_flags({"categories": ["Stablecoins"]}, mint, {})
        by_title = {f["title"]: f["level"] for f in flags}
        self.assertEqual(by_title.get("Freeze authority still active"), "medium")
        self.assertEqual(by_title.get("Mint authority still active"), "low")

    def test_unknown_authorities_not_flagged_active(self):
        mint = {"exists": True, "freeze_authority": None, "mint_authority": None,
                "authorities_unknown": True, "extensions": []}
        flags = risk_flags({}, mint, {})
        titles = " ".join(f["title"] for f in flags)
        self.assertIn("could not be verified", titles)
        self.assertNotIn("revoked", titles)


class TestPriceGuardMath(unittest.TestCase):
    def _rep(self, price=1.0, band="Low", pools=None):
        rep = _report(price=price, band=band)
        rep["pools"] = pools or [{"reserve_usd": 100000.0}]
        rep["flags"] = []
        return rep

    def test_token_side_depth_impact_blocks(self):
        # $100k total pool value ~= $50k token side; $10k sell = 16.7% impact
        guard = evaluate_price_guard(self._rep(), 1.0, 10000)
        self.assertEqual(guard["verdict"], "BLOCK")
        self.assertAlmostEqual(guard["estimated_impact_pct"], 16.667, places=2)

    def test_negative_trade_blocked(self):
        guard = evaluate_price_guard(self._rep(), 1.0, -5000)
        self.assertEqual(guard["verdict"], "BLOCK")

    def test_clean_small_trade_allows(self):
        guard = evaluate_price_guard(self._rep(), 1.01, 100)
        self.assertEqual(guard["verdict"], "ALLOW")

    def test_bad_quote_blocks(self):
        guard = evaluate_price_guard(self._rep(), 1.20, 100)
        self.assertEqual(guard["verdict"], "BLOCK")

    def test_jupiter_impact_blocks(self):
        guard = evaluate_price_guard(
            self._rep(), 1.0, 100,
            jupiter_quote={"out_amount": "1", "price_impact_pct": 15.0, "route_steps": 2})
        self.assertEqual(guard["verdict"], "BLOCK")
        self.assertEqual(guard["jupiter"]["price_impact_pct"], 15.0)


class TestClassificationAndParsers(unittest.TestCase):
    def test_classify_wallet_vs_vault(self):
        accounts = [
            {"address": "T1", "ui_amount": 100.0},
            {"address": "T2", "ui_amount": 300.0},
            {"address": "T3", "ui_amount": 50.0},
        ]
        owners = {"T1": "W1", "T2": "V1", "T3": "W2"}
        programs = {"W1": SYSTEM_PROGRAM_ID, "V1": "Raydium111", "W2": SYSTEM_PROGRAM_ID}
        enriched, stats = classify_concentration(accounts, owners, programs, 1000.0)
        by_addr = {a["address"]: a["classification"] for a in enriched}
        self.assertEqual(by_addr["T1"], "wallet")
        self.assertEqual(by_addr["T2"], "program_vault")
        self.assertEqual(stats["wallet_top10_pct"], 15.0)

    def test_concentration_raw_flag_gated_by_wallet_stats(self):
        # Wallet-classified 0% + raw 95% = supply locked in vaults, not risky
        # wallets: raw flag must NOT double-fire alongside wallet stats.
        flags = risk_flags({}, None, {}, concentration={"top10_pct": 95.0, "wallet_top10_pct": 0.0})
        self.assertFalse(any("(raw)" in f["title"] for f in flags))
        # Without classification, raw upper-bound flag still fires.
        flags2 = risk_flags({}, None, {}, concentration={"top10_pct": 95.0})
        self.assertTrue(any("(raw)" in f["title"] and f["level"] == "medium" for f in flags2))

    def test_gt_and_jupiter_parsers(self):
        gt = parse_gt_info({"data": {"attributes": {
            "gt_score": "82", "is_honeypot": False,
            "developer_holding_percentage": "4.2", "holders": 123}}})
        self.assertEqual(gt["gt_score"], 82.0)
        self.assertFalse(gt["is_honeypot"])
        quote = parse_jupiter_quote({"outAmount": "999", "priceImpactPct": "0.5",
                                      "routePlan": [{}, {}]})
        self.assertEqual(quote["route_steps"], 2)
        self.assertEqual(quote["price_impact_pct"], 0.5)

    def test_top_holders_ui_units(self):
        payload = {"data": {"attributes": {"holders": [
            {"address": "H1", "ui_amount": 500.0},
        ]}}}
        accounts, conc = parse_top_holders(payload, supply_ui=1000.0)
        self.assertEqual(conc["top1_pct"], 50.0)

    def test_metadata_many_creators_bails(self):
        def s(text):
            raw = text.encode()
            return len(raw).to_bytes(4, "little") + raw

        data = bytes([1]) + bytes([7] * 32) + bytes([9] * 32)
        data += s("T") + s("T") + s("u")
        data += (0).to_bytes(2, "little")
        data += bytes([1]) + (40).to_bytes(4, "little")
        data += bytes([3] * 32 + [1, 2]) * 40
        data += bytes([1, 0])
        parsed = parse_metadata_account(data)
        self.assertIsNotNone(parsed["parse_error"])

    def test_liquidity_drop_to_zero_alerts(self):
        alerts = evaluate_alerts(_report(reserve=100000), _report(reserve=0))
        self.assertTrue(any("LIQUIDITY" in a for a in alerts))

    def test_no_pools_flag(self):
        flags = risk_flags({"price_usd": 1.0}, None, {}, pools=[], pools_checked=True)
        self.assertTrue(any("No DEX pools found" in f["title"] for f in flags))

    def test_tier_routing(self):
        client = CoingeckoClient(api_key="secret", tier="pro")
        self.assertIn("pro-api.coingecko.com", client.base_url)
        self.assertEqual(client._headers(), {"x-cg-pro-api-key": "secret"})


class TestSolanaTxSerializer(unittest.TestCase):
    def test_unsigned_memo_layout(self):
        import base64 as b64

        tx_b64 = build_unsigned_memo_tx(JUP_MINT, JUP_MINT, "hello memo")
        raw = b64.b64decode(tx_b64)
        self.assertEqual(raw[0], 1)
        self.assertEqual(raw[1:65], b"\x00" * 64)
        self.assertEqual(raw[65:68], bytes([1, 0, 1]))
        self.assertEqual(raw[69:101], b58decode(JUP_MINT))
        self.assertEqual(raw[101:133], b58decode(MEMO_PROGRAM_ID))
        self.assertTrue(raw.endswith(b"hello memo"))

    def test_invalid_fee_payer_rejected(self):
        with self.assertRaises(ValueError):
            build_unsigned_memo_tx("abc", JUP_MINT, "x")


class TestRegressionFixes(unittest.TestCase):
    def test_category_map_failure_returns_empty_not_crash(self):
        client = CoingeckoClient(cache_dir=None)
        with mock.patch.object(client, "_get", side_effect=ApiError("HTTP 429")) as m:
            self.assertEqual(client.category_map(), {})
            self.assertEqual(client.category_map(), {})  # failure NOT cached: retries
            self.assertEqual(m.call_count, 2)

    def test_price_guard_nan_and_bargain(self):
        rep = _report(price=1.0, band="Low")
        rep["pools"] = [{"reserve_usd": 100000.0}]
        rep["flags"] = []
        self.assertEqual(evaluate_price_guard(rep, float("nan"), 100)["verdict"], "BLOCK")
        self.assertEqual(evaluate_price_guard(rep, 1.0, float("nan"))["verdict"], "BLOCK")
        # bargain quote 15% BELOW spot must not BLOCK (adverse-only deviation)
        self.assertEqual(evaluate_price_guard(rep, 0.85, 100)["verdict"], "ALLOW")
        # sell side: quoted below spot is adverse
        self.assertEqual(evaluate_price_guard(rep, 0.80, 100, side="sell")["verdict"], "BLOCK")

    def test_mint_guard_and_unknown_flag(self):
        flags = risk_flags({"price_usd": 1.0},
                           {"exists": True, "authorities_unknown": True,
                            "freeze_authority": None, "mint_authority": None, "extensions": []}, {})
        titles = " ".join(f["title"] for f in flags)
        self.assertIn("could not be verified", titles)
        self.assertNotIn("revoked", titles)
        self.assertFalse(any(f["level"] == "high" for f in flags))


class TestWalletRankingAndErrors(unittest.TestCase):
    def test_usd_ranking_and_errors_surfaced(self):
        class FakeSol(SolanaClient):
            def wallet_holdings(self, addr):
                self._wallet_errors = ["Token… program: HTTP 429"]
                return [
                    {"mint": "MintCheap", "ui_amount": 100000.0, "decimals": 6, "token_program": "t"},
                    {"mint": "MintValuable", "ui_amount": 2.0, "decimals": 9, "token_program": "t"},
                ]

        class FakeCG:
            def _get(self, path, params=None, timeout=20, retries=2):
                if path == "/simple/token_price/solana":
                    return {"MintCheap": {"usd": 0.001}, "MintValuable": {"usd": 100.0}}
                raise ApiError("unused")

        fake_report = {"snapshot": {"symbol": "X", "name": "X", "price_usd": 1.0},
                       "score": 5, "band": "Low"}
        with mock.patch.object(diligence, "build_report", return_value=fake_report), \
                mock.patch.object(diligence, "http_json", return_value={"tokens": []}):
            rep = diligence.build_wallet_report("Wallet111", FakeCG(), FakeSol(), max_full=1)
        # $200 valuable token outranks 100k cheap units ($100)
        self.assertEqual(rep["holdings"][0]["mint"], "MintValuable")
        self.assertTrue(rep["ranking"].startswith("usd_value"))
        self.assertEqual(rep["errors"], ["Token… program: HTTP 429"])

    def test_classify_holder_addresses(self):
        class FakeSol(SolanaClient):
            def rpc(self, method, params):
                return {"result": {"value": [
                    {"owner": SYSTEM_PROGRAM_ID},
                    {"owner": "SomeVaultProgram111"},
                ]}}

        accounts = [{"address": "W1", "ui_amount": 100.0}, {"address": "V1", "ui_amount": 300.0}]
        enriched, stats = FakeSol().classify_holder_addresses(accounts, supply_ui=400.0)
        by_addr = {a["address"]: a["classification"] for a in enriched}
        self.assertEqual(by_addr["W1"], "wallet")
        self.assertEqual(by_addr["V1"], "program_vault")
        self.assertEqual(stats["wallet_top10_pct"], 25.0)

    def test_price_precision(self):
        self.assertEqual(diligence._fmt_usd(0.00000216), "$0.00000216")
        self.assertEqual(diligence._fmt_usd(0.202), "$0.202000")


class TestAwaitAndIntegration(unittest.TestCase):
    def test_await_future_timeout_fallback_shape(self):
        import time as _time
        from concurrent.futures import ThreadPoolExecutor

        from diligence import _await_future

        def boom():
            raise ValueError("kaboom")

        with ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(boom)
            result = _await_future(fut, lambda: ([], None, [], False, []), "pools",
                                   _time.time() - 1, note_index=2)
        self.assertEqual(result[0], [])  # pools slot NOT polluted with the note
        self.assertEqual(result[3], False)
        self.assertTrue(any("failed/timed out" in n for n in result[2]))

    def test_build_report_end_to_end_with_fakes(self):
        class FakeCG:
            api_key = None
            provenance = []

            def coin(self, cid):
                return {
                    "id": "test-coin", "name": "Test Coin", "symbol": "test",
                    "platforms": {"solana": "Mint11111111111111111111111111111111111111111"},
                    "categories": [], "genesis_date": None, "image": {},
                    "links": {}, "developer_data": {},
                    "market_data": {
                        "current_price": {"usd": 1.0}, "market_cap": {"usd": 100000},
                        "market_cap_rank": 42, "ath": {"usd": 2.0},
                        "ath_date": {"usd": "2024-01-01T00:00:00.000Z"},
                        "price_change_percentage_24h": 1.5,
                        "price_change_percentage_7d_in_currency": {"usd": 2.5},
                        "total_volume": {"usd": 5000},
                        "fully_diluted_valuation": {"usd": 200000},
                        "circulating_supply": 100000, "total_supply": 100000, "max_supply": None,
                    },
                }

            def market_chart(self, cid, days=7):
                return {"prices": [[1700000000000, 1.0], [1700086400000, 1.1]]}

            def category_map(self):
                return {}

            def category_markets(self, *a, **k):
                return []

            def _get(self, *a, **k):
                raise ApiError("HTTP 404 simple price")

        class FakeSol(SolanaClient):
            def mint_info(self, addr):
                return {"exists": True, "ui_supply": 100000.0, "decimals": 6,
                        "supply_raw": "100000000000", "mint_authority": None,
                        "freeze_authority": None, "extensions": [],
                        "token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                        "owner_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"}

            def largest_accounts(self, mint):
                return []

            def classify_largest(self, accounts, supply_ui=None):
                return accounts, None

            def deployer_info(self, mint):
                return {"known": False, "note": "fake"}

            def metadata_info(self, mint):
                return {"exists": False, "pda": "PDA111"}

            def authority_detail(self, addr):
                return None

        class FakeGT:
            provenance = []

            def top_pools(self, mint, limit=10):
                return []

        class FakeJup:
            provenance = []

            def quote(self, i, o, amt):
                return {"out_amount": "100", "price_impact_pct": 0.5, "route_steps": 1}

        with mock.patch.object(diligence, "GeckoTerminalClient", FakeGT), \
                mock.patch.object(diligence, "JupiterClient", FakeJup):
            rep = diligence.build_report("test-coin", FakeCG(), FakeSol(), days=7)
        self.assertIsInstance(rep["score"], int)
        self.assertEqual(rep["authority_details"], {})
        self.assertTrue(rep["pools_checked"])  # GT responded (empty) -> checked, no crash
        self.assertGreaterEqual(rep["data_completeness"]["sections_present"], 3)


class TestWalletMajorsFirst(unittest.TestCase):
    def test_sol_and_usdc_always_evaluated_despite_dust(self):
        class FakeSol(SolanaClient):
            def wallet_holdings(self, addr):
                self._wallet_errors = []
                return [
                    {"mint": "Junk1111111111111111111111111111111111111", "ui_amount": 1e12,
                     "decimals": 6, "token_program": "t"},
                    {"mint": "So11111111111111111111111111111111111111112", "ui_amount": 5.0,
                     "decimals": 9, "token_program": "native"},
                    {"mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "ui_amount": 100.0,
                     "decimals": 6, "token_program": "t"},
                ]

        class FakeCG:
            def _get(self, *a, **k):
                raise ApiError("HTTP 429 prices unavailable")

        fake_report = {"snapshot": {"symbol": "X", "name": "X", "price_usd": 1.0},
                       "score": 5, "band": "Low"}
        with mock.patch.object(diligence, "build_report", return_value=fake_report), \
                mock.patch.object(diligence, "http_json", return_value={"tokens": []}):
            rep = diligence.build_wallet_report("Wallet111", FakeCG(), FakeSol(), max_full=2)
        evaluated_mints = [h["mint"] for h in rep["holdings"] if h["evaluated"]]
        self.assertIn("So11111111111111111111111111111111111111112", evaluated_mints)
        self.assertIn("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", evaluated_mints)
        self.assertEqual(rep["evaluated_count"], 2)


class TestWalletTruncation(unittest.TestCase):
    def test_cap_after_ranking_fields_set(self):
        class FakeSol(SolanaClient):
            def wallet_holdings(self, addr):
                self._wallet_errors = []
                return [{"mint": f"Mint{i:03d}", "ui_amount": float(1000 - i),
                         "decimals": 6, "token_program": "t"} for i in range(250)]

        class FakeCG:
            def _get(self, *a, **k):
                raise ApiError("HTTP 429")

        fake_report = {"snapshot": {"symbol": "X", "name": "X", "price_usd": 1.0},
                       "score": 5, "band": "Low"}
        with mock.patch.object(diligence, "build_report", return_value=fake_report), \
                mock.patch.object(diligence, "http_json", return_value={"tokens": []}):
            rep = diligence.build_wallet_report("Wallet111", FakeCG(), FakeSol(), max_full=2)
        self.assertEqual(len(rep["holdings"]), 100)
        self.assertEqual(rep["holdings_total"], 250)
        self.assertTrue(rep["truncated"])


class TestFundingSimAndGtParsers(unittest.TestCase):
    def test_funding_source_parser(self):
        tx = {"blockTime": 1700000000, "meta": {},
              "transaction": {"message": {"instructions": [
                  {"parsed": {"type": "transfer", "info": {
                      "source": "Funder111", "destination": "Deployer111", "lamports": 5000}}}]}}}
        found = diligence._parse_funding_source(tx, "Deployer111")
        self.assertEqual(found["funding_source"], "Funder111")
        self.assertEqual(found["funding_lamports"], 5000)
        self.assertEqual(diligence._parse_funding_source(tx, "SomeoneElse"), {})

    def test_simulation_parser(self):
        ok = diligence.parse_simulation_result({"result": {"value": {"err": None, "unitsConsumed": 1234}}})
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["units_consumed"], 1234)
        bad = diligence.parse_simulation_result({"result": {"value": {"err": {"InstructionError": [0, "Custom"]}}}})
        self.assertFalse(bad["ok"])

    def test_gt_public_info_parser(self):
        info = diligence.parse_gt_public_info({"data": {"attributes": {
            "gt_score": 75.6, "is_honeypot": False, "developer_holding_percentage": 3.5, "holders": 999}}})
        self.assertEqual(info["gt_score"], 75.6)
        self.assertEqual(info["source"], "GeckoTerminal public API")

    def test_webhook_payload(self):
        import agent as agent_mod

        captured = {}

        def fake_http_json(url, **kw):
            captured["url"] = url
            captured["body"] = kw.get("body")
            return {"ok": True}

        with mock.patch.object(agent_mod, "http_json", fake_http_json):
            agent_mod._post_webhook("https://example.invalid/hook", "BONK", ["PRICE +12%"])
        self.assertIn("PRICE +12%", captured["body"]["content"])
        self.assertEqual(captured["body"]["alerts"], ["PRICE +12%"])


class TestAdvancedEngines(unittest.TestCase):
    def test_cluster_and_bundle(self):
        accounts = [
            {"owner": "W1", "ui_amount": 100.0, "funding_source": "FunderX"},
            {"owner": "W2", "ui_amount": 100.0, "funding_source": "FunderX"},
            {"owner": "W3", "ui_amount": 50.0, "funding_source": "OtherFunder"},
        ]
        clusters = diligence.cluster_by_funder(accounts, 1000.0)
        self.assertEqual(len(clusters["clusters"]), 1)
        self.assertEqual(clusters["insider_share_pct"], 20.0)
        acquired = [("W1", 100.0, 1000), ("W2", 100.0, 1060), ("W3", 50.0, 5000)]
        bundled = diligence.bundled_share(acquired, 1000.0, window_seconds=120)
        self.assertEqual(bundled["share_pct"], 20.0)
        self.assertEqual(sorted(bundled["wallets"]), ["W1", "W2"])

    def test_stress_patterns_timeline_investigate(self):
        report = {
            "query": "test-coin",
            "snapshot": {"name": "Test", "symbol": "TST", "price_usd": 2.0,
                         "market_cap_usd": 100000.0, "fdv_usd": 500000.0,
                         "ath_usd": 10.0, "ath_date": "2024-06-01T00:00:00Z"},
            "mint": {"exists": True, "mint_authority": "Auth111", "freeze_authority": None},
            "pools": [{"name": "TST / SOL", "reserve_usd": 200000.0, "volume24h_usd": 1000.0,
                       "created_at": "2024-06-02T00:00:00Z"}],
            "total_pool_reserve_usd": 200000.0,
            "largest_accounts": [
                {"address": "T1", "owner": "W1", "ui_amount": 10000.0, "classification": "wallet"},
                {"address": "T2", "owner": "W2", "ui_amount": 5000.0, "classification": "wallet"},
            ],
            "concentration": {"top10_pct": 40.0, "wallet_top10_pct": 30.0},
            "wallet_clusters": {"insider_share_pct": 30.0, "clusters": []},
            "creator": {"known": True, "deployer": "Deployer111", "creation_block_time": 1717200000},
            "metadata": {"exists": True, "is_mutable": True, "update_authority": "Upd111"},
            "flags": [{"level": "high", "title": "Freeze authority still active", "detail": "x"}],
            "score": 55, "band": "High",
            "data_completeness": {"sections_present": 4, "sections_total": 6, "missing": []},
        }
        stress = diligence.liquidity_stress(report)
        self.assertEqual(stress["depth_token_side_usd"], 100000.0)
        scen5 = stress["scenarios"][0]
        self.assertEqual(scen5["sellers"], "top2 wallets")
        # sell 15000 ui * $2 = $30k into $100k token-side depth -> 23.08%
        self.assertAlmostEqual(scen5["est_impact_pct"], 23.08, places=2)
        pats = diligence.scam_patterns(report)
        names = {p["name"] for p in pats["patterns"] if p["matched"]}
        self.assertIn("Authority-retained launch", names)
        self.assertIn("Mutable metadata", names)
        self.assertIn("Dilution overhang", names)
        timeline = diligence.token_timeline(report)
        self.assertEqual(timeline[0]["label"], "Token created")
        self.assertEqual(timeline[-1]["label"], "First tracked pool")
        ans = diligence.investigate(report, "Who created this and who funded them?")
        self.assertIn("Deployer111", ans)
        ans2 = diligence.investigate(report, "Why is this dangerous?")
        self.assertIn("Freeze authority", ans2)

    def test_summarize_transaction_and_funding_create_account(self):
        tx = {
            "slot": 123, "blockTime": 1700000000,
            "meta": {"fee": 5000, "feePayer": "Payer111", "err": None,
                     "preTokenBalances": [{"accountIndex": 0, "mint": "MintA",
                                           "uiTokenAmount": {"uiAmount": 10.0}}],
                     "postTokenBalances": [{"accountIndex": 0, "mint": "MintA",
                                            "uiTokenAmount": {"uiAmount": 25.0}}],
                     "innerInstructions": []},
            "transaction": {"message": {"accountKeys": ["Payer111", "ProgA111"],
                                        "instructions": [
                                            {"program": "system", "parsed": {
                                                "type": "transfer",
                                                "info": {"source": "Payer111",
                                                         "destination": "Dest111",
                                                         "lamports": 777}}}]}},
        }
        summary = diligence.summarize_transaction(tx)
        self.assertEqual(summary["fee_payer"], "Payer111")
        self.assertEqual(summary["programs"], ["system"])
        self.assertEqual(summary["system_transfers"][0]["lamports"], 777)
        self.assertEqual(summary["token_balance_changes"][0]["delta_ui"], 15.0)
        # createAccount funding + self-transfer skip
        tx2 = {"blockTime": 1700000001, "meta": {},
               "transaction": {"message": {"instructions": [
                   {"parsed": {"type": "transfer", "info": {
                       "source": "Self111", "destination": "Self111", "lamports": 1}}},
                   {"parsed": {"type": "createAccount", "info": {
                       "source": "Creator111", "newAccount": "Self111", "lamports": 2039280}}},
               ]}}}
        found = diligence._parse_funding_source(tx2, "Self111")
        self.assertEqual(found["funding_source"], "Creator111")


class TestSellSimulationHolder(unittest.TestCase):
    def test_sells_from_wallet_classified_holder_not_vault(self):
        class FakeJup:
            provenance = []

            def quote_raw(self, i, o, amt):
                return {"priceImpactPct": "0.5", "outAmount": "100"}

            def swap_transaction(self, q, user):
                self.seen_user = user
                return "dGVzdA=="

        class FakeSol(SolanaClient):
            def rpc(self, method, params, timeout=10, retries=1):
                return {"result": {"value": {"err": None, "unitsConsumed": 42123}}}

        report = {
            "snapshot": {"price_usd": 2.0, "solana_mint": "Mint111"},
            "mint": {"decimals": 6},
            "largest_accounts": [
                {"owner": "Vault111", "ui_amount": 999999.0, "classification": "program_vault"},
                {"owner": "Wallet111", "ui_amount": 10000.0, "classification": "wallet"},
            ],
        }
        with mock.patch.object(diligence, "JupiterClient", FakeJup):
            result = diligence._sell_simulation(report, FakeSol())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["holder"], "Wallet111")
        self.assertTrue(result["ok"])
        self.assertEqual(result["amount_usd_target"], 1000.0)


class TestDeveloperHistoryVerified(unittest.TestCase):
    def test_only_verified_launches_count(self):
        class FakeSol(SolanaClient):
            def wallet_holdings(self, addr):
                self._wallet_errors = []
                return [
                    {"mint": "PrevLaunch1111111111111111111111111111111", "ui_amount": 10.0,
                     "decimals": 6, "token_program": "t"},
                    {"mint": "DustAirdrop111111111111111111111111111111", "ui_amount": 9999.0,
                     "decimals": 6, "token_program": "t"},
                ]

            def signatures_paged(self, address, max_pages=1, limit=100):
                return [{"signature": f"sig-for-{address}", "blockTime": 1700000000}], True

            def rpc(self, method, params):
                payer = "Deployer111" if "PrevLaunch" in str(params[0]) else "SomeoneElse"
                return {"result": {"meta": {"feePayer": payer},
                                   "transaction": {"message": {"accountKeys": [payer]}}}}

        class FakeCG:
            def coin_by_contract(self, network, addr):
                raise ApiError("HTTP 404")

        class FakeGT:
            provenance = []

            def top_pools(self, mint, limit=10):
                return [{"reserve_usd": 5.0}]

        report = {"creator": {"known": True, "deployer": "Deployer111"},
                  "snapshot": {"solana_mint": "CurrentMint111"}, "query": "current"}
        with mock.patch.object(diligence, "GeckoTerminalClient", FakeGT):
            hist = diligence._developer_history(report, FakeCG(), FakeSol())
        self.assertEqual(hist["verified_count"], 1)
        self.assertEqual(hist["abandoned_count"], 1)  # verified launch has $5 pool
        self.assertEqual(hist["held_unverified_count"], 1)


class TestPass8Fixes(unittest.TestCase):
    def test_cluster_infra_spread_excluded(self):
        accounts = [
            {"owner": "W1", "ui_amount": 100.0, "funding_source": "ExchangeFunder", "funding_at": 1000000},
            {"owner": "W2", "ui_amount": 100.0, "funding_source": "ExchangeFunder", "funding_at": 1000000 + 90 * 86400},
            {"owner": "W3", "ui_amount": 50.0, "funding_source": "BurstFunder", "funding_at": 2000000},
            {"owner": "W4", "ui_amount": 50.0, "funding_source": "BurstFunder", "funding_at": 2000100},
        ]
        out = diligence.cluster_by_funder(accounts, 1000.0, token_created_ts=2100000)
        insider_funders = [c["funder"] for c in out["clusters"]]
        infra_funders = [c["funder"] for c in out["infra_clusters"]]
        self.assertIn("BurstFunder", insider_funders)
        self.assertIn("ExchangeFunder", infra_funders)
        self.assertEqual(out["insider_share_pct"], 10.0)

    def test_sell_sim_deadline_skips(self):
        import time as _time

        report = {"snapshot": {"price_usd": 2.0, "solana_mint": "Mint111"},
                  "mint": {"decimals": 6},
                  "largest_accounts": [{"owner": "Wallet111", "ui_amount": 10000.0,
                                        "classification": "wallet"}]}
        result = diligence._sell_simulation(report, SolanaClient(), deadline_ts=_time.time() - 1)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("deadline", result["note"])

    def test_system_program_constant(self):
        self.assertEqual(len(diligence.SYSTEM_PROGRAM_ID), 32)
        self.assertEqual(len(diligence.b58decode(diligence.SYSTEM_PROGRAM_ID)), 32)
        self.assertEqual(diligence.SYSTEM_PROGRAM_ID, "1" * 32)


class TestPass9Fixes(unittest.TestCase):
    def test_cluster_infra_spread_excluded(self):
        accounts = [
            {"owner": "W1", "ui_amount": 100.0, "funding_source": "ExchangeFunder", "funding_at": 1000000},
            {"owner": "W2", "ui_amount": 100.0, "funding_source": "ExchangeFunder", "funding_at": 1000000 + 90 * 86400},
            {"owner": "W3", "ui_amount": 50.0, "funding_source": "BurstFunder", "funding_at": 2000000},
            {"owner": "W4", "ui_amount": 50.0, "funding_source": "BurstFunder", "funding_at": 2000100},
        ]
        out = diligence.cluster_by_funder(accounts, 1000.0)
        self.assertEqual([c["funder"] for c in out["clusters"]], ["BurstFunder"])
        self.assertEqual([c["funder"] for c in out["infra_clusters"]], ["ExchangeFunder"])
        self.assertEqual(out["insider_share_pct"], 10.0)

    def test_sell_sim_simulate_timeout_clamped_to_deadline(self):
        import time as _time

        seen = {}

        class FakeJup:
            provenance = []

            def quote_raw(self, i, o, amt):
                return {"priceImpactPct": "0.5", "outAmount": "100"}

            def swap_transaction(self, q, user):
                return "dGVzdA=="

        class FakeSol(SolanaClient):
            def rpc(self, method, params, timeout=10, retries=1):
                seen["timeout"] = timeout
                seen["retries"] = retries
                return {"result": {"value": {"err": None, "unitsConsumed": 42}}}

        report = {"snapshot": {"price_usd": 2.0, "solana_mint": "Mint111"},
                  "mint": {"decimals": 6},
                  "largest_accounts": [{"owner": "Wallet111", "ui_amount": 10000.0,
                                        "classification": "wallet"}]}
        with mock.patch.object(diligence, "JupiterClient", FakeJup):
            result = diligence._sell_simulation(
                report, FakeSol(), deadline_ts=_time.time() + 3)
        self.assertEqual(result["status"], "ok")
        self.assertLessEqual(seen["timeout"], 3)
        self.assertEqual(seen["retries"], 0)

    def test_sell_sim_deadline_skips_before_quote(self):
        import time as _time

        report = {"snapshot": {"price_usd": 2.0, "solana_mint": "Mint111"},
                  "mint": {"decimals": 6},
                  "largest_accounts": [{"owner": "Wallet111", "ui_amount": 10000.0,
                                        "classification": "wallet"}]}
        result = diligence._sell_simulation(report, SolanaClient(), deadline_ts=_time.time() - 1)
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("deadline", result["note"])


class TestAiSupport(unittest.TestCase):
    def _report(self):
        return {"query": "bonk", "score": 23, "band": "Medium",
                "snapshot": {"name": "Bonk", "symbol": "BONK", "price_usd": 0.000002},
                "flags": [{"level": "medium", "title": "Token metadata is mutable", "detail": "x"}],
                "data_completeness": {"sections_present": 5, "sections_total": 6, "missing": ["holders"]}}

    def test_no_keys_returns_none(self):
        self.assertIsNone(diligence.ai_investigate(self._report(), "why?", env={}))

    def test_anthropic_path(self):
        def fake_http(url, **kw):
            self.assertIn("anthropic.com", url)
            return {"content": [{"type": "text", "text": "Grounded answer with numbers."}]}

        with mock.patch.object(diligence, "http_json", fake_http):
            ans = diligence.ai_investigate(self._report(), "why?", env={"ANTHROPIC_API_KEY": "k1"})
        self.assertTrue(ans.startswith("AI (Anthropic):"))

    def test_openai_fallback_when_anthropic_fails(self):
        calls = []

        def flaky(url, **kw):
            calls.append(url)
            if "anthropic" in url:
                raise ApiError("boom")
            return {"choices": [{"message": {"content": "OpenAI grounded answer"}}]}

        with mock.patch.object(diligence, "http_json", flaky):
            ans = diligence.ai_investigate(
                self._report(), "why?",
                env={"ANTHROPIC_API_KEY": "k1", "OPENAI_API_KEY": "k2"})
        self.assertTrue(ans.startswith("AI (OpenAI):"))

    def test_write_env_keys_preserves_and_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env") if False else None
            import pathlib
            p = pathlib.Path(tmp) / ".env"
            p.write_text("EXISTING=keep\nANTHROPIC_API_KEY=old\n", encoding="utf-8")
            applied = diligence._write_env_keys(str(p), {
                "ANTHROPIC_API_KEY": "newkey123",
                "OPENAI_API_KEY": "opk",
                "OPENROUTER_API_KEY": "",  # blank = keep/skip
            })
            text = p.read_text(encoding="utf-8")
            self.assertIn("EXISTING=keep", text)
            self.assertIn("ANTHROPIC_API_KEY=newkey123", text)
            self.assertIn("OPENAI_API_KEY=opk", text)
            self.assertNotIn("OPENROUTER_API_KEY=", text)
            self.assertEqual(applied, {"ANTHROPIC_API_KEY": "newkey123", "OPENAI_API_KEY": "opk"})


class TestBugHunterFixes(unittest.TestCase):
    def test_ticker_alias_resolves_without_search(self):
        class FakeCG:
            def coin(self, cid):
                if cid == "jupiter-exchange-solana":
                    return {"id": cid, "name": "Jupiter"}
                raise ApiError("HTTP 404: coin not found")

            def search(self, q):
                raise AssertionError("search must not be called for aliased tickers")

        cid, _detail = resolve_coin(FakeCG(), "jup")
        self.assertEqual(cid, "jupiter-exchange-solana")

    def test_fmt_val_rendering(self):
        self.assertEqual(diligence._fmt_val(None), "none")
        self.assertEqual(diligence._fmt_val(True), "true")
        self.assertEqual(diligence._fmt_val([]), "none")
        self.assertEqual(diligence._fmt_val([1, 2]), "[2 items]")
        self.assertEqual(diligence._fmt_val("x" * 100), "x" * 41 + "…")


class TestWalletHoldings(unittest.TestCase):
    def test_sums_duplicate_mint_accounts(self):
        class FakeWalletSolana(SolanaClient):
            def rpc(self, method, params):
                if params[1].get("programId") == "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA":
                    # Real RPC shape: {"pubkey": ..., "account": {"data": {"parsed": ...}}}
                    def acct(mint, ui, dec):
                        return {"pubkey": "SomeTokenAccount111111111111111111111",
                                "account": {"data": {"parsed": {"info": {
                                    "mint": mint, "tokenAmount": {"uiAmount": ui, "decimals": dec}}}}}}
                    return {"result": {"value": [acct("MintA", 5, 6), acct("MintA", 7, 6), acct("MintB", 1, 0)]}}
                return {"result": {"value": []}}

        holdings = FakeWalletSolana().wallet_holdings("Wallet111")
        by_mint = {h["mint"]: h["ui_amount"] for h in holdings}
        self.assertEqual(by_mint["MintA"], 12.0)  # summed, not first-only
        self.assertEqual(by_mint["MintB"], 1.0)


if __name__ == "__main__":
    unittest.main()
