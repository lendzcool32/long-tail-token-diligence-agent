"""Core logic for the Solana token due-diligence agent.

Data sources (no fabricated numbers anywhere in this module):
  * CoinGecko API  -- coin detail, market chart, search, category markets,
                      and (with an API key) the onchain token endpoint.
  * Solana JSON-RPC -- mint account parsing (supply, decimals,
                      mint/freeze authorities) via a public RPC endpoint.

The risk score is a transparent heuristic over explicit flags, exported
with the flags themselves so a reader can audit every point.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import re
import statistics
import time
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request

COINGECKO_BASE = "https://api.coingecko.com/api/v3"
DEFAULT_RPC_URL = "https://api.mainnet-beta.solana.com"
USER_AGENT = "long-tail-token-diligence-agent/1.0"


class ApiError(Exception):
    """Raised when an upstream API returns an error or non-JSON body."""


def _safe_url(url):
    """scheme://host only — never leak path/query/userinfo secrets into errors."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{host}{port}"
    except Exception:
        return "<url>"


def http_json(url, *, method="GET", body=None, headers=None, timeout=20, retries=2):
    """JSON request with bounded retries on 429/5xx (honours Retry-After)."""
    data = None
    final_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        final_headers.update(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        final_headers["Content-Type"] = "application/json"
    last_exc = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=final_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8", "replace")
            except Exception:
                raw = ""
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if retryable and attempt < retries:
                wait = 1.0 * (attempt + 1)
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after:
                    try:
                        # Cap aggressively: a 30s+ Retry-After makes the demo
                        # feel frozen; degrading one section beats stalling.
                        # Validate finite/non-negative (NaN/-1 must not crash).
                        _ra = float(retry_after)
                        if _ra == _ra and _ra not in (float("inf"), float("-inf")):
                            wait = min(max(_ra, 0.0), 5.0)
                    except (ValueError, TypeError):
                        pass
                time.sleep(wait)
                last_exc = exc
                continue
            message = raw.strip()
            try:
                parsed = json.loads(raw)
                err = parsed.get("error") or parsed.get("status", {}).get("error_message")
                if isinstance(err, dict):  # JSON-RPC style {"error": {"message": ...}}
                    err = err.get("message") or str(err)
                if err:
                    message = str(err)
            except (ValueError, AttributeError):
                pass
            raise ApiError(f"HTTP {exc.code} from {_safe_url(url)}: {message[:300]}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                last_exc = exc
                continue
            raise ApiError(
                f"network error calling {_safe_url(url)}: {getattr(exc, 'reason', exc)}"
            ) from exc
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise ApiError(f"non-JSON response from {_safe_url(url)}") from exc
    raise ApiError(f"request failed after retries: {last_exc}")


# --------------------------------------------------------------------------
# CoinGecko client
# --------------------------------------------------------------------------

class CoingeckoClient:
    def __init__(self, api_key=None, base_url=COINGECKO_BASE, cache_dir=None, cache_ttl=60, tier=None):
        self.tier = (tier or os.environ.get("COINGECKO_TIER") or "public").strip().lower()
        if self.tier == "pro" and base_url == COINGECKO_BASE:
            base_url = "https://pro-api.coingecko.com/api/v3"
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or None
        self.cache_dir = cache_dir
        self.cache_ttl = cache_ttl  # seconds; 0 disables (used by monitor mode)
        self.provenance = []  # per-call audit log: endpoint, cached?, timestamp
        self._stale_hits = []  # endpoints served stale-on-error during this client life

    def _log_provenance(self, source, endpoint, cached):
        self.provenance.append({
            "source": source, "endpoint": endpoint, "cached": cached,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        if len(self.provenance) > 500:  # keep server-mode memory bounded
            del self.provenance[:100]

    def _headers(self):
        if self.api_key:
            if self.tier == "pro":
                return {"x-cg-pro-api-key": self.api_key}
            # Demo keys (and Analyst keys against the public base) use this.
            return {"x-cg-demo-api-key": self.api_key}
        return {}

    def _cache_path(self, url):
        digest = hashlib.sha256(f"{getattr(self, 'tier', 'public')}:{url}".encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, digest + ".json")

    def _get(self, path, params=None, timeout=12, retries=1):
        qs = urllib.parse.urlencode(params or {})
        url = f"{self.base_url}{path}" + (f"?{qs}" if qs else "")
        if self.cache_dir and self.cache_ttl > 0:
            cache_file = self._cache_path(url)
            try:
                if os.path.isfile(cache_file) and (time.time() - os.path.getmtime(cache_file)) < self.cache_ttl:
                    with open(cache_file, encoding="utf-8") as fh:
                        cached_data = json.load(fh)
                    self._log_provenance("coingecko", path, True)
                    return cached_data
            except (OSError, ValueError):
                pass
        try:
            data = http_json(url, headers=self._headers(), timeout=timeout, retries=retries)
        except ApiError:
            # Stale-on-error: expired cache (<24h) beats no data at all
            # (labelled via provenance + _stale_hits note with age upstream).
            if self.cache_dir:
                cache_file = self._cache_path(url)
                try:
                    age_h = (time.time() - os.path.getmtime(cache_file)) / 3600
                    if age_h <= 24:
                        with open(cache_file, encoding="utf-8") as fh:
                            stale = json.load(fh)
                        self._stale_hits.append(f"{path} (~{age_h:.1f}h old)")
                        self._log_provenance("coingecko", path, True)
                        return stale
                except (OSError, ValueError):
                    pass
            self._log_provenance("coingecko", path, False)
            raise
        self._log_provenance("coingecko", path, False)
        if self.cache_dir and self.cache_ttl > 0:
            try:
                os.makedirs(self.cache_dir, exist_ok=True)
                final_path = self._cache_path(url)
                tmp_path = f"{final_path}.{os.getpid()}.tmp"
                with open(tmp_path, "w", encoding="utf-8") as fh:
                    json.dump(data, fh)
                os.replace(tmp_path, final_path)  # atomic: readers never see partial JSON
            except OSError:
                pass
        return data

    def ping(self):
        return self._get("/ping")

    def search(self, query):
        data = self._get("/search", {"query": query}, timeout=6, retries=0)
        return data.get("coins", []) if isinstance(data, dict) else []

    def coin_by_contract(self, network, address):
        """Resolve a contract address to a coin detail (public endpoint)."""
        return self._get(
            f"/coins/{urllib.parse.quote(network, safe='')}/contract/{urllib.parse.quote(address, safe='')}",
            {
                "localization": "false",
                "tickers": "false",
                "market_data": "true",
                "community_data": "false",
                "developer_data": "true",
                "sparkline": "false",
            },
        )

    def category_map(self):
        """CoinGecko category name(lower) -> category id, via /coins/categories/list."""
        if getattr(self, "_category_map_cache", None) is None:
            try:
                rows = self._get("/coins/categories/list", timeout=10, retries=1)
                self._category_map_cache = {
                    str(r.get("name", "")).lower(): r.get("id")
                    for r in (rows or []) if isinstance(r, dict) and r.get("id")
                }
            except ApiError:
                pass  # never cache failures: retry on the next report
        return getattr(self, "_category_map_cache", None) or {}

    def coin(self, coin_id):
        return self._get(
            f"/coins/{urllib.parse.quote(coin_id, safe='')}",
            {
                "localization": "false",
                "tickers": "false",
                "market_data": "true",
                "community_data": "false",
                "developer_data": "true",
                "sparkline": "false",
            },
        )

    def market_chart(self, coin_id, days=7, vs_currency="usd"):
        return self._get(
            f"/coins/{urllib.parse.quote(coin_id, safe='')}/market_chart",
            {"vs_currency": vs_currency, "days": days},
        )

    def category_markets(self, category_slug, per_page=5, vs_currency="usd"):
        # Best-effort context only: short timeout, no retries (this endpoint
        # occasionally takes ~60s upstream; it must never stall a report).
        return self._get(
            "/coins/markets",
            {
                "vs_currency": vs_currency,
                "category": category_slug,
                "per_page": per_page,
                "page": 1,
                "sparkline": "false",
            },
            timeout=8,
            retries=0,
        )

    def onchain_token(self, network, address):
        """Analyst/Demo-plan endpoint; raises ApiError when unavailable."""
        return self._get(
            f"/onchain/networks/{urllib.parse.quote(network, safe='')}"
            f"/tokens/{urllib.parse.quote(address, safe='')}"
        )

    def onchain_token_info(self, network, address):
        """GeckoTerminal intel via CoinGecko onchain info (Analyst/Demo)."""
        return self._get(
            f"/onchain/networks/{urllib.parse.quote(network, safe='')}"
            f"/tokens/{urllib.parse.quote(address, safe='')}/info",
            timeout=10, retries=1,
        )

    def onchain_top_holders(self, network, address):
        """Top token holders by contract address (Analyst/Demo plan)."""
        return self._get(
            f"/onchain/networks/{urllib.parse.quote(network, safe='')}"
            f"/tokens/{urllib.parse.quote(address, safe='')}/top_holders"
        )

    def onchain_pools(self, network, address):
        """Top pools for a token by contract address (Analyst/Demo)."""
        return self._get(
            f"/onchain/networks/{urllib.parse.quote(network, safe='')}"
            f"/tokens/{urllib.parse.quote(address, safe='')}/pools",
            {"page": 1}, timeout=10, retries=1,
        )


# --------------------------------------------------------------------------
# Solana RPC client
# --------------------------------------------------------------------------

class SolanaClient:
    def __init__(self, rpc_url=DEFAULT_RPC_URL):
        self.rpc_url = rpc_url
        self.provenance = []

    def rpc(self, method, params, timeout=10, retries=1):
        try:
            result = http_json(
                self.rpc_url,
                method="POST",
                body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                timeout=timeout, retries=retries,
            )
        except ApiError:
            self.provenance.append({
                "source": "solana-rpc", "endpoint": method, "cached": False,
                "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            raise
        self.provenance.append({
            "source": "solana-rpc", "endpoint": method, "cached": False,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        if len(self.provenance) > 500:
            del self.provenance[:100]
        if isinstance(result, dict) and result.get("error"):
            err = result["error"]
            message = err.get("message") if isinstance(err, dict) else str(err)
            raise ApiError(f"Solana RPC error for {method}: {message}")
        return result

    def mint_info(self, address):
        payload = self.rpc(
            "getAccountInfo",
            [address, {"encoding": "jsonParsed", "commitment": "finalized"}],
        )
        info = parse_mint_account(payload)
        if info.get("exists"):
            return info
        # Fall back to getTokenSupply (also covers accounts the parsed
        # view could not decode).
        try:
            supply = self.rpc("getTokenSupply", [address])
            value = supply.get("result", {}).get("value", {})
            if value:
                return {
                    "exists": True,
                    "owner_program": None,
                    "supply_raw": value.get("amount"),
                    "decimals": value.get("decimals"),
                    "ui_supply": value.get("uiAmount"),
                    "mint_authority": None,
                    "freeze_authority": None,
                    "authorities_unknown": True,
                    "note": "Supply read via getTokenSupply; authorities unavailable.",
                }
        except ApiError:
            pass
        return {"exists": False, "note": "No mint account found at this address."}

    def account_info(self, address, encoding="jsonParsed"):
        payload = self.rpc(
            "getAccountInfo",
            [address, {"encoding": encoding, "commitment": "finalized"}],
        )
        result = payload.get("result") or {}
        return result.get("value")

    def largest_accounts(self, mint_address):
        # Public RPC rate-limits this heavy call aggressively (HTTP 429 after
        # ~15s of server time per attempt). Fast-fail instead: one attempt,
        # short timeout, no retries — degradation is honestly labelled in
        # the report, and keyed users get CoinGecko top_holders instead.
        payload = http_json(
            self.rpc_url,
            method="POST",
            body={"jsonrpc": "2.0", "id": 1, "method": "getTokenLargestAccounts",
                  "params": [mint_address, {"commitment": "finalized"}]},
            timeout=6,
            retries=0,
        )
        if isinstance(payload, dict) and payload.get("error"):
            err = payload["error"]
            raise ApiError(f"Solana RPC error for getTokenLargestAccounts: "
                           f"{err.get('message') if isinstance(err, dict) else err}")
        return parse_largest_accounts(payload)

    def classify_largest(self, accounts, supply_ui=None):
        """Enrich largest accounts with wallet/staked/vault classification.

        Two getMultipleAccounts calls: token accounts -> owners, then owner
        accounts -> their owning program. Best-effort: any failure returns
        the raw accounts with no stats (caller labels accordingly).
        """
        if not accounts:
            return accounts, None
        try:
            addrs = [a.get("address") for a in accounts[:20] if a.get("address")]
            if not addrs:
                return accounts, None
            payload = self.rpc(
                "getMultipleAccounts",
                [addrs, {"encoding": "jsonParsed", "commitment": "finalized"}],
            )
            values = ((payload.get("result") or {}).get("value") or [])
            if len(values) != len(addrs):
                return accounts, None  # non-conforming RPC: bail unclassified
            owners = {}
            for entry, addr in zip(values, addrs):
                parsed = (((entry or {}).get("data") or {}).get("parsed") or {})
                owner = (parsed.get("info") or {}).get("owner")
                if owner:
                    owners[addr] = owner
            uniq = sorted(set(owners.values()))
            if not uniq:
                return accounts, None
            opayload = self.rpc(
                "getMultipleAccounts",
                [uniq, {"encoding": "base64", "commitment": "finalized"}],
            )
            ovalues = ((opayload.get("result") or {}).get("value") or [])
            programs = {addr: (entry or {}).get("owner") for entry, addr in zip(ovalues, uniq)}
            return classify_concentration(accounts, owners, programs, supply_ui)
        except (ApiError, TypeError, ValueError, AttributeError):
            return accounts, None

    def wallet_holdings(self, wallet_address):
        """All SPL + Token-2022 token accounts of a wallet (no signing).

        Per-program RPC failures are collected in self._wallet_errors and
        never silently read as "empty wallet".
        """
        holdings = []
        by_mint = {}
        self._wallet_errors = []
        for program_id in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
            try:
                payload = self.rpc(
                    "getTokenAccountsByOwner",
                    [wallet_address, {"programId": program_id},
                     {"encoding": "jsonParsed", "commitment": "finalized"}],
                )
            except ApiError as exc:
                self._wallet_errors.append(f"{program_id[:6]}… program: {exc}")
                continue
            for entry in ((payload.get("result") or {}).get("value") or []):
                if not isinstance(entry, dict):
                    continue
                # NOTE: getTokenAccountsByOwner nests the account under
                # {"pubkey": ..., "account": {...}} — unlike getMultipleAccounts.
                account = entry.get("account") if isinstance(entry.get("account"), dict) else entry
                info = (((account.get("data") or {}).get("parsed") or {}).get("info") or {})
                mint = info.get("mint")
                amount = info.get("tokenAmount") or {}
                if not mint:
                    continue
                ui_amount = _to_float(amount.get("uiAmount")) or 0.0
                if mint in by_mint:  # same mint, multiple token accounts: sum them
                    by_mint[mint]["ui_amount"] = (by_mint[mint]["ui_amount"] or 0) + ui_amount
                    continue
                entry = {
                    "mint": mint,
                    "ui_amount": ui_amount,
                    "decimals": amount.get("decimals"),
                    "token_program": program_id,
                }
                by_mint[mint] = entry
                holdings.append(entry)
        try:
            bal = self.rpc("getBalance", [wallet_address, {"commitment": "finalized"}])
            lamports = ((bal.get("result") or {}).get("value")) or 0
            if lamports:
                if SOL_MINT in by_mint:  # wSOL token account already counted: merge
                    by_mint[SOL_MINT]["ui_amount"] = (by_mint[SOL_MINT]["ui_amount"] or 0) + lamports / 1e9
                else:
                    entry = {"mint": SOL_MINT, "ui_amount": lamports / 1e9,
                             "decimals": 9, "token_program": "native"}
                    by_mint[SOL_MINT] = entry
                    holdings.append(entry)
        except (ApiError, AttributeError, TypeError) as exc:
            self._wallet_errors.append(f"native SOL balance: {exc}")
        holdings.sort(key=lambda h: h["ui_amount"] or 0, reverse=True)
        return holdings  # uncapped here; USD ranking + display caps happen in build_wallet_report/UI

    def classify_holder_addresses(self, accounts, supply_ui=None):
        """Classify CoinGecko top_holders entries (addresses are wallets).

        One getMultipleAccounts over the holder addresses -> their owning
        programs -> wallet/staked/vault labels via classify_concentration.
        Best-effort: any failure returns accounts unclassified.
        """
        if not accounts:
            return accounts, None
        try:
            addrs = [a.get("address") for a in accounts[:20] if a.get("address")]
            if not addrs:
                return accounts, None
            payload = self.rpc(
                "getMultipleAccounts",
                [addrs, {"encoding": "base64", "commitment": "finalized"}],
            )
            values = ((payload.get("result") or {}).get("value") or [])
            if len(values) != len(addrs):
                return accounts, None
            programs = {addr: (entry or {}).get("owner") for entry, addr in zip(values, addrs)}
            owners = {addr: addr for addr in addrs}
            return classify_concentration(accounts, owners, programs, supply_ui)
        except (ApiError, AttributeError, TypeError):
            return accounts, None

    def signatures_paged(self, address, max_pages=2, limit=250):
        """Newest-first signatures, following `before` up to max_pages.

        Returns (signatures, reached_end). reached_end is True only when a
        page returned fewer than `limit` entries, i.e. the oldest entry is
        genuinely the account's first transaction (creation).
        """
        collected = []
        before = None
        for _ in range(max_pages):
            params = {"limit": limit}
            if before:
                params["before"] = before
            payload = self.rpc("getSignaturesForAddress", [address, params])
            page = (payload.get("result") or [])
            if not isinstance(page, list):
                break
            collected.extend(page)
            if len(page) < limit:
                return collected, True
            before = page[-1].get("signature")
            if not before:
                break
        return collected, False

    def deployer_info(self, mint_address):
        """Best-effort creator fingerprint from the mint's creation tx.

        Only possible when the mint account's full signature history fits
        in the paged cap (true for young/small tokens). For heavily traded
        tokens the trace honestly reports 'unknown' instead of guessing.
        """
        out = {"known": False, "deployer": None, "creation_block_time": None,
               "creation_signature": None, "deployer_tx_count_observed": None,
               "deployer_first_seen": None, "capped": True}
        try:
            sigs, reached_end = self.signatures_paged(mint_address, max_pages=2)
        except ApiError:
            return out
        if not sigs or not reached_end:
            out["note"] = ("Mint history exceeds tracing cap (heavily traded token); "
                           "creator cannot be traced to a creation transaction via public RPC caps.")
            return out
        oldest = sigs[-1]
        out["creation_signature"] = oldest.get("signature")
        out["creation_block_time"] = oldest.get("blockTime")
        try:
            tx = self.rpc(
                "getTransaction",
                [oldest["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
            ).get("result") or {}
        except (ApiError, KeyError, TypeError):
            return out
        payer = ((tx.get("meta") or {}).get("feePayer"))
        if not payer:
            return out
        out["deployer"] = payer
        out["known"] = True
        dsigs = []
        try:
            dsigs = self.rpc("getSignaturesForAddress", [payer, {"limit": 100}]).get("result") or []
            out["deployer_tx_count_observed"] = len(dsigs)
            out["capped"] = len(dsigs) >= 100
            if dsigs and len(dsigs) < 100:
                out["deployer_first_seen"] = dsigs[-1].get("blockTime")
        except ApiError:
            pass
        # Funding-source trace: who first sent SOL to the deployer wallet?
        # Scan the deployer's oldest three transactions (funding may not be
        # in the very first one if early txs are unrelated).
        try:
            if dsigs and len(dsigs) < 100:
                for _sig_entry in reversed(dsigs[-3:]):
                    oldest_d = _sig_entry.get("signature")
                    if not oldest_d:
                        continue
                    dtx = self.rpc(
                        "getTransaction",
                        [oldest_d, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
                    ).get("result") or {}
                    funding = _parse_funding_source(dtx, payer)
                    if funding:
                        out.update(funding)
                        break
        except (ApiError, KeyError, TypeError, IndexError):
            pass
        return out

    def metadata_info(self, mint_address):
        """Metaplex metadata PDA: update authority + mutability."""
        pda, bump = metadata_pda(mint_address)
        value = self.account_info(pda, encoding="base64")
        if not value:
            return {"exists": False, "pda": pda, "bump": bump}
        data_field = value.get("data") or []
        raw_b64 = data_field[0] if isinstance(data_field, list) and data_field else None
        if not raw_b64:
            return {"exists": False, "pda": pda, "bump": bump, "note": "undecodable account data"}
        parsed = parse_metadata_account(base64.b64decode(raw_b64))
        parsed["pda"] = pda
        parsed["bump"] = bump
        return parsed

    def authority_detail(self, address):
        """If address is an SPL multisig, return {m, n}; else None."""
        if not address or address == "unknown":
            return None
        try:
            value = self.account_info(address, encoding="jsonParsed")
        except ApiError:
            return None
        if not value:
            return None
        data = value.get("data") or {}
        parsed = data.get("parsed") or {}
        if parsed.get("type") == "multisig":
            info = parsed.get("info") or {}
            signers = info.get("signers") or []
            return {
                "m": info.get("numRequiredSigners") or info.get("m"),
                "n": info.get("numValidSigners") or len(signers),
                "signers": signers,
            }
        return None


# --------------------------------------------------------------------------
# Base58 + PDA derivation + Metaplex metadata parsing (pure, no deps)
# --------------------------------------------------------------------------

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58_ALPHABET)}
METADATA_PROGRAM_ID = "metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s"
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SYSTEM_PROGRAM_ID = "11111111111111111111111111111111"  # 32 ones = 32 zero bytes
STAKE_PROGRAM_ID = "Stake11111111111111111111111111111111111111"
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT_MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
_ED25519_P = 2**255 - 19
_ED25519_D = (-121665 * pow(121666, _ED25519_P - 2, _ED25519_P)) % _ED25519_P


def b58decode(text):
    num = 0
    for ch in text or "":
        if ch not in _B58_INDEX:
            raise ValueError(f"invalid base58 character {ch!r}")
        num = num * 58 + _B58_INDEX[ch]
    leading_zeros = len(text) - len(text.lstrip("1"))
    body = num.to_bytes((num.bit_length() + 7) // 8, "big") if num > 0 else b""
    return b"\x00" * leading_zeros + body


def b58encode(data):
    if not data:
        return ""
    num = int.from_bytes(data, "big")
    encoded = ""
    while num > 0:
        num, rem = divmod(num, 58)
        encoded = _B58_ALPHABET[rem] + encoded
    leading_zeros = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading_zeros + encoded


def _is_on_curve(point_bytes):
    """Ed25519 compressed-point check (for PDA off-curve test)."""
    if len(point_bytes) != 32:
        return False
    y = int.from_bytes(point_bytes, "little") & (2**255 - 1)
    if y >= _ED25519_P:
        return False
    # x^2 = (y^2 - 1) / (d*y^2 + 1) mod p ; on curve iff x^2 is a QR mod p
    d = _ED25519_D
    y2 = y * y % _ED25519_P
    x2 = (y2 - 1) * pow(d * y2 + 1, _ED25519_P - 2, _ED25519_P) % _ED25519_P
    if x2 == 0:
        return True
    return pow(x2, (_ED25519_P - 1) // 2, _ED25519_P) == 1


def find_program_address(seeds, program_id_bytes):
    """Derive a PDA: first (bump from 255 down) hash that lands off-curve."""
    import hashlib as _hashlib

    for bump in range(255, -1, -1):
        digest = _hashlib.sha256(
            b"".join(seeds) + bytes([bump]) + program_id_bytes + b"ProgramDerivedAddress"
        ).digest()
        if not _is_on_curve(digest):
            return digest, bump
    raise ApiError("no viable PDA bump found")


def metadata_pda(mint_address):
    """Metaplex metadata PDA for a mint: seeds [metadata, program, mint]."""
    program_bytes = b58decode(METADATA_PROGRAM_ID)
    mint_bytes = b58decode(mint_address)
    if len(mint_bytes) != 32:
        raise ValueError(f"mint address must decode to 32 bytes, got {len(mint_bytes)}")
    digest, bump = find_program_address(
        [b"metadata", program_bytes, mint_bytes], program_bytes
    )
    return b58encode(digest), bump


def parse_metadata_account(data):
    """Parse Borsh Token-Metadata account bytes (defensive; never raises).

    Layout: key(1) update_authority(32) mint(32) name str(u32+utf8)
    symbol str uri str seller_fee_basis_points(u16)
    creators opt(1; if 1: u32 count + count*(address32, verified u8, share u8))
    primary_sale_happened(1) is_mutable(1). Trailing edition fields ignored.
    """
    out = {"parse_error": None}
    try:
        if not data or len(data) < 1 + 32 + 32:
            out["parse_error"] = "account too short"
            return out
        off = 1
        out["update_authority"] = b58encode(data[off:off + 32]); off += 32
        out["mint"] = b58encode(data[off:off + 32]); off += 32

        def read_str(off):
            ln = int.from_bytes(data[off:off + 4], "little"); off += 4
            # Metaplex pads strings with NULs to fixed capacities.
            s = data[off:off + ln].decode("utf-8", "replace").rstrip("\x00"); off += ln
            return s, off

        out["name"], off = read_str(off)
        out["symbol"], off = read_str(off)
        out["uri"], off = read_str(off)
        off += 2  # seller_fee_basis_points
        creators_opt = data[off]; off += 1
        creators = []
        if creators_opt == 1:
            count = int.from_bytes(data[off:off + 4], "little"); off += 4
            if count > 32:  # bail rather than misalign is_mutable offset
                out["parse_error"] = "too many creators (>32) to parse safely"
                return out
            for _ in range(count):
                creators.append({
                    "address": b58encode(data[off:off + 32]),
                    "verified": bool(data[off + 32]),
                    "share": data[off + 33],
                })
                off += 34
        out["creators"] = creators
        off += 1  # primary_sale_happened
        out["is_mutable"] = bool(data[off])
        out["exists"] = True
    except Exception as exc:  # IndexError/UnicodeError/struct issues -> degrade
        out["parse_error"] = f"could not parse metadata account: {exc}"
    return out


def _to_float(value):
    try:
        return float(value) if value is not None else None
    except (ValueError, TypeError):
        return None


def _rel_id(item, rel_name):
    rel = (item.get("relationships") or {}).get(rel_name) or {}
    data = rel.get("data") or {}
    return data.get("id")


class GeckoTerminalClient:
    """Public pools API (api.geckoterminal.com, no key required).

    Used as a labelled fallback when no CoinGecko API key is set, so raw
    long-tail mints still get pool/liquidity depth. Every pool in a report
    carries its source, and no number is ever shown without one.
    """

    BASE = "https://api.geckoterminal.com/api/v2"

    def __init__(self):
        self.provenance = []

    def top_pools(self, mint_address, limit=10):
        url = (
            f"{self.BASE}/networks/solana/tokens/"
            f"{urllib.parse.quote(mint_address, safe='')}/pools"
            f"?page=1&limit={int(limit)}"
        )
        cache_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache", "gt")
        cache_file = os.path.join(cache_dir, f"{mint_address}.json")
        cached_payload = None
        try:
            with open(cache_file, encoding="utf-8") as fh:
                cached_payload = json.load(fh)
        except (OSError, ValueError):
            cached_payload = None
        fresh = False
        if cached_payload is not None:
            try:
                fresh = (time.time() - os.path.getmtime(cache_file)) < 300
            except OSError:
                fresh = False
        if fresh:
            self._log("cached")
            return parse_pools(cached_payload, mint_address)
        _stale_ok = False
        if cached_payload is not None:
            try:
                _stale_ok = (time.time() - os.path.getmtime(cache_file)) < 86400
            except OSError:
                _stale_ok = False
        try:
            data = http_json(url, timeout=8, retries=0)
        except ApiError:
            self._log("live-failed")
            if cached_payload is not None and _stale_ok:  # stale-on-error (<24h), like CoinGecko cache
                self._log("cached")
                return parse_pools(cached_payload, mint_address)
            raise
        self._log("live")
        try:
            os.makedirs(cache_dir, exist_ok=True)
            tmp = f"{cache_file}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, cache_file)
        except OSError:
            pass
        return parse_pools(data, mint_address)

    def _log(self, mode):
        self.provenance.append({"source": "geckoterminal", "endpoint": "/tokens/{mint}/pools",
                                "cached": mode == "cached",
                                "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})

    def token_info(self, mint_address):
        """Keyless GT token intel via GeckoTerminal public API."""
        url = f"{self.BASE}/networks/solana/tokens/{urllib.parse.quote(mint_address, safe='')}"
        try:
            data = http_json(url, timeout=8, retries=0)
        except ApiError:
            self.provenance.append({"source": "geckoterminal", "endpoint": "/tokens/{mint}",
                                    "cached": False, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            raise
        self.provenance.append({"source": "geckoterminal", "endpoint": "/tokens/{mint}",
                                "cached": False, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        return parse_gt_public_info(data)


def parse_pools(payload, mint_address):
    """Normalize CoinGecko-onchain / GeckoTerminal pool payloads (same shape).

    Returns [{name, dex, reserve_usd, volume24h_usd, price_usd, is_base}]
    sorted by reserve descending. `price_usd` is only set when the queried
    token is the pool's base token (otherwise it would be the other side's
    price, which must never be mislabelled as this token's price).
    """
    pools = []
    for item in (payload or {}).get("data", []) or []:
        attrs = item.get("attributes") or {}
        # Relationship ids are network-prefixed ("solana_<address>") by both
        # GeckoTerminal and CoinGecko onchain payloads; compare bare addresses.
        base_rel = _rel_id(item, "base_token") or ""
        is_base = base_rel.rsplit("_", 1)[-1] == mint_address
        volume = attrs.get("volume_usd")
        if isinstance(volume, dict):
            volume24 = _to_float(volume.get("h24"))
        else:
            volume24 = _to_float(attrs.get("volume_usd_24h") or attrs.get("volume_h24"))
        txns = attrs.get("transactions") or {}
        txns_h24 = txns.get("h24") if isinstance(txns, dict) else None
        pools.append(
            {
                "name": attrs.get("name"),
                "dex": ((_rel_id(item, "dex") or "").rsplit("_", 1)[-1] or None),
                "reserve_usd": _to_float(attrs.get("reserve_in_usd")),
                "volume24h_usd": volume24,
                "price_usd": _to_float(attrs.get("base_token_price_usd")) if is_base else None,
                "is_base": bool(is_base),
                "created_at": attrs.get("pool_created_at"),
                "address": attrs.get("address"),
                "fdv_usd": _to_float(attrs.get("fdv_usd")),
                "txns_h24": {
                    "buys": (txns_h24 or {}).get("buys"),
                    "sells": (txns_h24 or {}).get("sells"),
                    "buyers": (txns_h24 or {}).get("buyers"),
                    "sellers": (txns_h24 or {}).get("sellers"),
                    "unique_traders": (txns_h24 or {}).get("unique_traders"),
                } if isinstance(txns_h24, dict) else None,
            }
        )
    pools.sort(key=lambda p: p["reserve_usd"] or 0, reverse=True)
    return pools


def parse_largest_accounts(payload):
    """Normalize getTokenLargestAccounts -> [{address, ui_amount}] (desc)."""
    value = ((payload or {}).get("result") or {}).get("value") or []
    accounts = []
    for entry in value:
        if isinstance(entry, dict) and entry.get("address"):
            accounts.append({
                "address": entry["address"],
                "ui_amount": _to_float(entry.get("uiAmount")),
                "amount_raw": entry.get("amount"),
            })
    accounts.sort(key=lambda a: a["ui_amount"] or 0, reverse=True)
    return accounts


def concentration_stats(accounts, supply_ui):
    """Top-N share of supply. NOTE: token ACCOUNTS, not unique wallets —
    pool vaults, CEX wallets and vesting accounts are included, so shares
    are an upper-bound concentration signal, always labelled as such."""
    if not supply_ui or not accounts:
        return None
    out = {}
    for n in (1, 5, 10, 20):
        top = sum(a["ui_amount"] or 0 for a in accounts[:n])
        out[f"top{n}_pct"] = round(top / supply_ui * 100, 2)
    out["accounts_examined"] = len(accounts)
    return out


def parse_top_holders(payload, supply_raw=None, supply_ui=None):
    """Parse CoinGecko onchain top_holders (defensive about field names).

    Returns (accounts, concentration) where accounts are
    [{address, ui_amount, share_pct}] sorted desc by share/amount.
    Percentages from the API are used when present; otherwise shares are
    computed from raw amounts against raw supply.
    """
    attrs = (((payload or {}).get("data") or {}).get("attributes") or {})
    entries = attrs.get("holders") or attrs.get("top_holders") or attrs.get("items") or []
    accounts = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        address = e.get("address") or e.get("holder_address") or e.get("owner")
        if not address:
            continue
        pct = _to_float(e.get("percentage") or e.get("percentage_of_supply") or e.get("share_percent"))
        amount = None
        amount_is_ui = False
        for key in ("ui_amount", "uiAmount"):
            amount = _to_float(e.get(key))
            if amount is not None:
                amount_is_ui = True
                break
        if amount is None:
            for key in ("amount", "value", "balance"):
                amount = _to_float(e.get(key))
                if amount is not None:
                    break
        share = pct
        if share is None and amount is not None:
            # Units matter: UI amounts divide by UI supply, raw amounts by
            # raw supply. Unknown units => share stays None (never guessed).
            try:
                if amount_is_ui and supply_ui:
                    share = amount / float(supply_ui) * 100
                elif not amount_is_ui and supply_raw:
                    share = amount / float(supply_raw) * 100
            except (TypeError, ValueError, ZeroDivisionError):
                share = None
        accounts.append({"address": address, "ui_amount": amount, "share_pct": share})
    if any(a["share_pct"] is not None for a in accounts):
        accounts.sort(key=lambda a: a["share_pct"] or 0, reverse=True)
    else:
        accounts.sort(key=lambda a: a["ui_amount"] or 0, reverse=True)
    concentration = None
    if accounts and all(a["share_pct"] is not None for a in accounts):
        concentration = {f"top{n}_pct": round(sum(a["share_pct"] for a in accounts[:n]), 2) for n in (1, 5, 10, 20)}
        concentration["accounts_examined"] = len(accounts)
    return accounts, concentration


def classify_concentration(accounts, owners_by_token_account, program_by_owner, supply_ui):
    """Label largest token accounts wallet/staked/program-vault via owners.

    owners_by_token_account: token_account_address -> owner wallet address
    program_by_owner: wallet address -> owner PROGRAM of that account
    (System Program = real wallet; Stake = staked; anything else = program
    vault/lock/PDA such as a DEX pool). Returns (enriched, wallet_stats).
    This separates freely-sellable concentration from locked pool supply —
    the single most misleading number in naive top-10 holder checks.
    """
    enriched = []
    for acct in accounts or []:
        owner = owners_by_token_account.get(acct.get("address"))
        program = program_by_owner.get(owner) if owner else None
        if program == SYSTEM_PROGRAM_ID:
            classification = "wallet"
        elif program == STAKE_PROGRAM_ID:
            classification = "staked"
        elif program:
            classification = "program_vault"
        elif owner:
            classification = "unknown"
        else:
            classification = "unclassified"
        enriched.append({**acct, "owner": owner, "owner_program": program,
                         "classification": classification})
    stats = {}
    if supply_ui:
        for n in (10, 20):
            wallet_sum = sum(a["ui_amount"] or 0 for a in enriched[:n] if a["classification"] == "wallet")
            stats[f"wallet_top{n}_pct"] = round(wallet_sum / supply_ui * 100, 2)
    return enriched, (stats or None)


def parse_mint_account(payload):
    """Pure parser for a getAccountInfo(jsonParsed) response. Testable offline."""
    result = (payload or {}).get("result", {})
    value = result.get("value") if isinstance(result, dict) else None
    if not value:
        return {"exists": False}
    parsed = value.get("data", {}).get("parsed", {}) if isinstance(value.get("data"), dict) else {}
    # CRITICAL guard: only real SPL/Token-2022 mints may report authorities.
    # Any other account (token account, program, wallet) must never read as
    # "authorities revoked" — that would be a false-safety verdict.
    if not isinstance(parsed, dict) or parsed.get("type") != "mint" \
            or value.get("owner") not in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
        return {"exists": False,
                "note": "Account is not a parseable SPL/Token-2022 mint; authorities unknown."}
    info = parsed.get("info", {}) if isinstance(parsed, dict) else {}
    decimals = info.get("decimals")
    raw_supply = info.get("supply")
    ui_supply = None  # computed below only when decimals are known
    try:
        if raw_supply is not None and decimals is not None:
            ui_supply = int(raw_supply) / (10 ** int(decimals))
    except (ValueError, TypeError):
        ui_supply = None
    extensions = []
    for ext in info.get("extensions") or []:
        if isinstance(ext, dict):
            extensions.append({
                "name": ext.get("extension"),
                "state": ext.get("state") if isinstance(ext.get("state"), dict) else {},
            })
    return {
        "exists": True,
        "owner_program": value.get("owner"),
        "token_program": parsed.get("program") or value.get("owner"),
        "extensions": extensions,
        "supply_raw": raw_supply,
        "decimals": decimals,
        "ui_supply": ui_supply,
        "mint_authority": info.get("mintAuthority"),
        "freeze_authority": info.get("freezeAuthority"),
    }


# --------------------------------------------------------------------------
# Report building
# --------------------------------------------------------------------------

_BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def looks_like_mint(text):
    return bool(_BASE58_RE.match(text or ""))


def slugify(text):
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (text or "").lower())).strip("-")


_TICKER_ALIASES = {
    "JUP": "jupiter-exchange-solana", "BONK": "bonk", "SOL": "solana",
    "USDC": "usd-coin", "USDT": "tether", "WIF": "dogwifcoin",
    "PYTH": "pyth-network", "RAY": "raydium", "ORCA": "orca",
    "LINK": "chainlink", "ETH": "ethereum", "BTC": "bitcoin",
}


def resolve_coin(client, query):
    """Return (coin_id, detail_dict). Raises ApiError if unresolvable.

    Only a 404 falls through to search; rate-limit/server errors propagate
    (silently substituting a search result can return the WRONG token).
    Search results are accepted only on exact id/symbol/name match.
    Well-known tickers resolve via a static alias map first (cache-friendly,
    no search call needed under rate limits).
    """
    _alias = _TICKER_ALIASES.get(str(query).strip().upper())
    if _alias and _alias != query:
        try:
            _detail = client.coin(_alias)
            if isinstance(_detail, dict) and _detail.get("id"):
                return _detail["id"], _detail
        except ApiError:
            pass
    try:
        detail = client.coin(query)
        if isinstance(detail, dict) and detail.get("id"):
            return detail["id"], detail
    except ApiError as exc:
        if "404" not in str(exc):
            raise
    results = client.search(query)
    q = query.strip().lower()
    matches = [
        c for c in results
        if (c.get("id") or "").lower() == q or (c.get("symbol") or "").lower() == q
        or (c.get("name") or "").lower() == q
    ]
    if not matches:
        names = ", ".join(str(c.get("id")) for c in results[:5]) or "none"
        raise ApiError(f"no exact CoinGecko match for {query!r} (search returned: {names})")
    pick = matches[0]
    detail = None
    if len(matches) > 1:
        # Ambiguous symbol (e.g. PEPE on ETH vs SOL): prefer the deployment
        # with a Solana platform instead of silently taking search order.
        for cand in matches[:4]:
            try:
                cand_detail = client.coin(cand["id"])
            except ApiError:
                continue
            platforms = (cand_detail.get("platforms") or {}) if isinstance(cand_detail, dict) else {}
            if isinstance(platforms, dict) and platforms.get("solana"):
                pick, detail = cand, cand_detail
                break
    coin_id = pick["id"]
    fetched = detail or client.coin(coin_id)
    if not isinstance(fetched, dict):
        raise ApiError("unexpected CoinGecko coin payload (not an object)")
    return coin_id, fetched


def extract_snapshot(detail):
    md = detail.get("market_data", {}) or {}

    def usd(field):
        block = md.get(field, {}) or {}
        return block.get("usd") if isinstance(block, dict) else None

    platforms = detail.get("platforms", {}) or {}
    solana_mint = None
    if isinstance(platforms, dict):
        solana_mint = platforms.get("solana") or None
    links = detail.get("links") or {}
    homepage_list = [h for h in (links.get("homepage") or []) if h] if isinstance(links, dict) else []
    dev = detail.get("developer_data") or {}
    commit_series = dev.get("last_4_weeks_commit_activity_series") or [] if isinstance(dev, dict) else []
    try:
        commits_4w = sum(int(w.get("total") or 0) for w in commit_series if isinstance(w, dict))
    except (TypeError, ValueError):
        commits_4w = None
    return {
        "name": detail.get("name"),
        "symbol": (detail.get("symbol") or "").upper() or None,
        "coingecko_id": detail.get("id"),
        "categories": [c for c in (detail.get("categories") or []) if c],
        "solana_mint": solana_mint,
        "price_usd": usd("current_price"),
        "market_cap_usd": usd("market_cap"),
        "rank": md.get("market_cap_rank"),
        "ath_usd": usd("ath"),
        "ath_date": (md.get("ath_date") or {}).get("usd"),
        "change_24h_pct": md.get("price_change_percentage_24h"),
        "change_7d_pct": md.get("price_change_percentage_7d_in_currency", {}).get("usd")
        if isinstance(md.get("price_change_percentage_7d_in_currency"), dict)
        else None,
        "volume_24h_usd": usd("total_volume"),
        "circulating_supply": md.get("circulating_supply"),
        "total_supply": md.get("total_supply"),
        "fdv_usd": usd("fully_diluted_valuation"),
        "max_supply": md.get("max_supply"),
        "homepage": homepage_list[0] if homepage_list else None,
        "twitter": links.get("twitter_screen_name") if isinstance(links, dict) else None,
        "github": (links.get("repos_url", {}).get("github") or [None])[0]
        if isinstance(links.get("repos_url"), dict) else None,
        "dev_commits_last_4_weeks": commits_4w,
        "genesis_date": detail.get("genesis_date"),
        "image_url": ((detail.get("image") or {}).get("large") or (detail.get("image") or {}).get("small"))
        if isinstance(detail.get("image"), dict) else None,
    }


def chart_stats(prices):
    points = []
    for p in prices or []:
        try:
            if len(p) >= 2 and p[1] is not None:
                points.append((float(p[0]), float(p[1])))
        except (TypeError, ValueError, IndexError):
            continue
    if not points:
        return {}
    values = [v for _, v in points]
    first, last = values[0], values[-1]
    # Downsampled price series for chart rendering (dashboard / SVG).
    step = max(1, len(points) // 120)
    series = [[ts, v] for ts, v in points[::step]]
    if series and tuple(series[-1]) != points[-1]:
        series.append(list(points[-1]))
    stats = {
        "points": len(values),
        "first_usd": first,
        "last_usd": last,
        "change_pct": ((last - first) / first * 100) if first else None,
        "high_usd": max(values),
        "low_usd": min(values),
        "range_pct": ((max(values) - min(values)) / first * 100) if first else None,
        "series": series,
    }
    returns = [
        (values[i] - values[i - 1]) / values[i - 1]
        for i in range(1, len(values))
        if values[i - 1]
    ]
    if len(returns) >= 3:
        stats["daily_return_stdev_pct"] = statistics.pstdev(returns) * 100
    return stats


def risk_flags(snapshot, mint_info, stats, pools=None, total_pool_reserve_usd=None,
               extensions=None, concentration=None, creator=None, metadata=None, now_ts=None,
               exit_slippage=None, gt_info=None, authority_details=None, pools_checked=False,
               sell_simulation=None, wallet_clusters=None, developer_history=None):
    """Transparent, rule-based flags. Each dict: level/title/detail."""
    flags = []

    def add(level, title, detail, points=None):
        flag = {"level": level, "title": title, "detail": detail}
        if points is not None:
            flag["points"] = points
        flags.append(flag)

    if mint_info:
        if not mint_info.get("exists"):
            add("medium", "Solana mint not found",
                "No token mint account exists at the configured Solana address.")
        else:
            freeze = mint_info.get("freeze_authority")
            mint_auth = mint_info.get("mint_authority")
            if mint_info.get("authorities_unknown"):
                add("info", "Mint authorities could not be verified",
                    "Supply was readable but authority fields were unavailable from this RPC response — scored as unknown, not revoked.")
            # Context downgrades: multisig custody (m>=2) and stablecoin
            # issuers (who legitimately need mint authority) score lower
            # than a lone EOA holding the same authority.
            _order = ["low", "medium", "high"]

            def _downgrade(level):
                idx = _order.index(level)
                return _order[max(0, idx - 1)]

            _auth = authority_details or {}
            _is_stablecoin = any("stablecoin" in str(c).lower() for c in (snapshot.get("categories") or []))
            freeze_level = "high"
            mint_level = "medium"
            if _is_stablecoin:
                freeze_level = _downgrade(freeze_level)
                mint_level = _downgrade(mint_level)
            freeze_msig = _auth.get("freeze") or {}
            mint_msig = _auth.get("mint") or {}
            if (freeze_msig.get("m") or 0) >= 2:
                freeze_level = _downgrade(freeze_level)
            if (mint_msig.get("m") or 0) >= 2:
                mint_level = _downgrade(mint_level)
            if freeze:
                msig_note = (f" Held by {freeze_msig.get('m')}-of-{freeze_msig.get('n')} multisig."
                             if (freeze_msig.get("m") or 0) >= 2 else "")
                context_note = " Stablecoin issuer context." if _is_stablecoin else ""
                add(freeze_level, "Freeze authority still active",
                    f"Freeze authority {freeze} can freeze holder accounts.{msig_note}{context_note}")
            if mint_auth:
                msig_note = (f" Held by {mint_msig.get('m')}-of-{mint_msig.get('n')} multisig."
                             if (mint_msig.get("m") or 0) >= 2 else "")
                context_note = " Stablecoin issuers legitimately mint/redeem supply." if _is_stablecoin else ""
                add(mint_level, "Mint authority still active",
                    f"Mint authority {mint_auth} can create new supply.{msig_note}{context_note}")
            if not freeze and not mint_auth and not mint_info.get("authorities_unknown"):
                add("info", "Mint/freeze authorities revoked",
                    "Neither mint nor freeze authority is set on the Solana mint.")
            if mint_info.get("ui_supply") is not None:
                add("info", "Circulating supply (Solana)",
                    f"uiAmount supply is {mint_info['ui_supply']:,.0f}.")
                if snapshot.get("total_supply") and snapshot.get("circulating_supply"):
                    if snapshot["circulating_supply"] < snapshot["total_supply"]:
                        _locked_frac = 1 - snapshot["circulating_supply"] / snapshot["total_supply"]
                        add("low", "Circulating < total supply",
                            "Locked/unreleased supply remains; check unlock schedule.",
                            points=6 if _locked_frac > 0.5 else (4 if _locked_frac > 0.25 else 3))

    price = snapshot.get("price_usd")
    ath = snapshot.get("ath_usd")
    if price and ath and ath > 0:
        drawdown = (ath - price) / ath * 100
        if drawdown >= 90:
            add("medium", f"{drawdown:.0f}% below all-time high",
                f"ATH {_fmt_usd(ath)} ({snapshot.get('ath_date') or 'date n/a'}) vs now ${price:,.4f}.",
                points=12 if drawdown >= 95 else 10)
        elif drawdown >= 70:
            add("low", f"{drawdown:.0f}% below all-time high",
                f"ATH {_fmt_usd(ath)} vs now ${price:,.4f}.",
                points=7 if drawdown >= 80 else 4)

    change24 = snapshot.get("change_24h_pct")
    if change24 is not None and abs(change24) >= 20:
        add("medium", f"Sharp 24h move ({change24:+.1f}%)",
            "Moves of 20%+ in a day warrant checking the news/pools behind it.")

    mcap = snapshot.get("market_cap_usd")
    volume = snapshot.get("volume_24h_usd")
    if mcap and volume is not None and mcap > 0:
        ratio = volume / mcap * 100
        if ratio < 0.5:
            add("medium", f"Thin volume ($ {ratio:.2f}% of market cap / 24h)",
                f"24h volume ${volume:,.0f} vs market cap ${mcap:,.0f}.",
                points=max(4.0, round(10 - ratio * 10, 1)))

    if stats.get("daily_return_stdev_pct") is not None and stats["daily_return_stdev_pct"] >= 8:
        add("medium", f"High volatility (stdev {stats['daily_return_stdev_pct']:.1f}% per step)",
            f"{stats.get('points')} chart points analysed over the requested window.")

    rank = snapshot.get("rank")
    if rank and rank > 500:
        add("info", f"Small-cap token (market-cap rank #{rank})",
            "Lower-ranked tokens typically have thinner liquidity and less coverage.")

    if total_pool_reserve_usd is not None:
        if total_pool_reserve_usd < 100_000:
            add("medium", f"Thin total DEX liquidity (${total_pool_reserve_usd:,.0f} across top pools)",
                "Exits of even modest size will move the price; check pool depth before sizing in.",
                points=12 if total_pool_reserve_usd < 10000 else 10)
        elif total_pool_reserve_usd < 1_000_000:
            add("low", f"Modest total DEX liquidity (${total_pool_reserve_usd:,.0f} across top pools)",
                "Liquidity is workable but not deep.",
                points=5 if total_pool_reserve_usd < 500000 else 3)
        reserves = [p.get("reserve_usd") or 0 for p in (pools or [])]
        if len(reserves) >= 3 and total_pool_reserve_usd > 0:
            top_share = max(reserves) / total_pool_reserve_usd * 100 if reserves else 0
            if top_share > 80:
                add("low", f"Liquidity concentrated in one pool ({top_share:.0f}% of top-pool reserves)",
                    "Execution depends heavily on a single venue.")

    # --- Token-2022 extension traps (invisible to classic SPL checks) ---
    exts = extensions if extensions is not None else ((mint_info or {}).get("extensions") or [])
    known_exts = set()
    for ext in exts:
        ename = ext.get("name")
        estate = ext.get("state") or {}
        known_exts.add(ename)
        if ename == "permanentDelegate" and estate.get("delegate"):
            add("high", "Permanent delegate enabled",
                f"Delegate {estate['delegate']} can transfer/burn tokens from ANY account, bypassing holder consent.")
        elif ename == "transferHook" and estate.get("programId"):
            add("high", "Transfer hook program attached",
                f"Hook program {estate['programId']} runs on every transfer and can block/revert them.")
        elif ename == "defaultAccountState" and estate.get("state") == "frozen":
            add("high", "New accounts frozen by default",
                "Token accounts start frozen and must be individually unfrozen by an authority.")
        elif ename == "transferFeeConfig":
            bps = estate.get("transferFeeBasisPoints")
            newest = (estate.get("newestTransferFee") or {}).get("transferFeeBasisPoints")
            try:
                bps_val = max(int(bps or 0), int(newest or 0))
            except (TypeError, ValueError):
                bps_val = 0
            if bps_val >= 1000:
                add("high", f"Transfer fee {bps_val / 100:.2f}%",
                    "A double-digit percentage is withheld from every transfer by the mint configuration.")
            elif bps_val > 0:
                add("medium", f"Transfer fee {bps_val / 100:.2f}%",
                    "Every transfer is taxed by the mint configuration; check who receives the withheld fees.")
            elif any("authorit" in str(k).lower() and v for k, v in estate.items()):
                add("low", "Transfer fee currently 0% but fee authority is set",
                    "The fee authority can raise the transfer fee later without holder consent.")
        elif ename == "tokenMetadata" and estate.get("updateAuthority"):
            add("medium", "Token-2022 metadata is mutable",
                f"Update authority {estate['updateAuthority']} can change name/symbol/URI stored on the mint.")
        elif ename == "mintCloseAuthority" and any(estate.values()):
            add("medium", "Mint close authority set",
                f"Close authority {next(iter(estate.values()))} can close the mint under Token-2022 rules.")
        elif ename == "nonTransferable":
            add("info", "Non-transferable token (Token-2022)",
                "Holders cannot transfer this token between accounts by design (soulbound-style).")
        elif ename in ("confidentialTransfer", "confidentialTransferMint"):
            add("low", "Confidential transfers enabled",
                "Balances/transfers can be privacy-wrapped under Token-2022; recipient amounts are less transparent.")
        elif ename == "interestBearing":
            add("info", "Interest-bearing mint (Token-2022)",
                "UiAmount supply accrues over time by design; raw supply understates economic supply.")
    unknown_exts = sorted(str(e) for e in known_exts if e and e not in {
        "permanentDelegate", "transferHook", "defaultAccountState", "transferFeeConfig",
        "mintCloseAuthority", "nonTransferable", "confidentialTransfer", "interestBearing",
        "metadataPointer", "tokenMetadata", "groupPointer", "groupMember", "tokenGroup",
        "tokenGroupMember", "confidentialTransferMint", "memoTransfer", "pausable",
    })
    if unknown_exts:
        add("info", f"Other Token-2022 extensions present: {', '.join(unknown_exts)}",
            "Extensions not individually scored by this heuristic; inspect them before sizing in.")
    if any((e.get("name") == "pausable") and ((e.get("state") or {}).get("authority")) for e in exts):
        add("medium", "Pausable extension present",
            "An authority can pause transfers mint-wide under Token-2022 rules.")

    # --- Dilution overhang (FDV vs market cap) ---
    fdv, mcap_val = snapshot.get("fdv_usd"), snapshot.get("market_cap_usd")
    if fdv and mcap_val:
        ratio = fdv / mcap_val
        if ratio >= 10:
            add("medium", f"FDV is {ratio:.1f}x market cap",
                f"Fully diluted valuation {_fmt_usd(fdv, 0)} vs market cap {_fmt_usd(mcap_val, 0)} — large future supply overhang.",
                points=12)
        elif ratio >= 3:
            add("low", f"FDV is {ratio:.1f}x market cap",
                "Meaningful dilution overhang if max supply is ever issued.", points=6)

    # --- Official presence (only when CoinGecko fields were extracted) ---
    if ("homepage" in snapshot or "twitter" in snapshot) and not snapshot.get("homepage") and not snapshot.get("twitter"):
        add("low", "No homepage or socials listed on CoinGecko",
            "Legitimate projects almost always list at least one official channel.")

    # --- Circulating supply cross-check (CoinGecko vs Solana RPC) ---
    circ = snapshot.get("circulating_supply")
    onchain_supply = (mint_info or {}).get("ui_supply")
    if circ and onchain_supply:
        diff_pct = abs(onchain_supply - circ) / circ * 100
        if diff_pct > 25:
            add("info", f"Supply figures disagree by {diff_pct:.0f}%",
                f"CoinGecko circulating {circ:,.0f} vs Solana uiAmount supply {onchain_supply:,.0f} (locked/vesting accounting differs).")

    # --- Pool age / turnover / flow imbalance ---
    if pools:
        from datetime import datetime, timezone as _tz

        now = now_ts or time.time()
        created_ts = []
        for pool in pools:
            raw_created = pool.get("created_at")
            if raw_created:
                try:
                    created_ts.append(datetime.fromisoformat(str(raw_created).replace("Z", "+00:00")).timestamp())
                except ValueError:
                    pass
        if created_ts:
            age_days = max(0.0, (now - min(created_ts)) / 86400)
            if age_days < 7:
                add("medium", f"Oldest top pool is only {age_days:.1f} days old",
                    "Brand-new pool liquidity: price history and exit depth are unproven.",
                    points=12 if age_days < 1 else 10)
            elif age_days < 30:
                add("low", f"Oldest top pool is {age_days:.1f} days old",
                    "Young pool by blue-chip standards; treat early prices as fragile.",
                    points=5 if age_days < 14 else 3)
        total_vol24 = sum(p.get("volume24h_usd") or 0 for p in pools)
        if total_pool_reserve_usd and total_vol24 / total_pool_reserve_usd >= 5:
            add("low", f"24h pool volume is {total_vol24 / total_pool_reserve_usd:.1f}x tracked reserves",
                "Heuristic churn warning: volume far exceeding pool depth can indicate wash/recycled trading.")
        top_pool = max(pools, key=lambda p: p.get("reserve_usd") or 0)
        txns = top_pool.get("txns_h24") or {}
        buys, sells = txns.get("buys"), txns.get("sells")
        if isinstance(buys, (int, float)) and isinstance(sells, (int, float)) and (buys + sells) >= 100:
            buy_share = buys / (buys + sells) * 100
            if buy_share >= 90 or buy_share <= 10:
                add("low", f"Extreme buy/sell imbalance in largest pool ({buy_share:.0f}% buys)",
                    f"{int(buys)} buys vs {int(sells)} sells in 24h on {top_pool.get('name') or 'largest pool'}.")

    # --- Holder concentration (owner-classified when available) ---
    if concentration:
        top10 = concentration.get("top10_pct")
        wallet_top10 = concentration.get("wallet_top10_pct")
        if wallet_top10 is not None:
            raw_part = f"{top10:.1f}%" if top10 is not None else "n/a"
            detail = (f"Owner-classified wallet share within the top-10 token accounts "
                      f"(raw incl. pool vaults: {raw_part} vs wallet-classified {wallet_top10:.1f}%).")
            _wpts = max(3, min(25, round(wallet_top10 / 4)))
            if wallet_top10 >= 80:
                add("high", f"Wallet-classified share of top-10 accounts: {wallet_top10:.1f}%", detail, points=_wpts)
            elif wallet_top10 >= 50:
                add("medium", f"Wallet-classified share of top-10 accounts: {wallet_top10:.1f}%", detail, points=_wpts)
            elif wallet_top10 >= 25:
                add("low", f"Wallet-classified share of top-10 accounts: {wallet_top10:.1f}%", detail, points=_wpts)
        if top10 is not None and top10 >= 65 and wallet_top10 is None:
            add("medium", f"Top 10 token accounts hold {top10:.1f}% of supply (raw)",
                "Includes pool vaults/CEX/vesting wallets, so this is an upper bound — still, exit liquidity is concentrated.")
        elif top10 is not None and top10 >= 40 and wallet_top10 is None:
            add("low", f"Top 10 token accounts hold {top10:.1f}% of supply",
                "Includes pool vaults/CEX wallets; verify who the largest accounts belong to.")

    # --- Creator fingerprint freshness ---
    if creator and creator.get("known"):
        if creator.get("creation_block_time") and now_ts:
            age_days = max(0.0, (now_ts - creator["creation_block_time"]) / 86400)
            if age_days < 7:
                add("medium", f"Token mint created only {age_days:.1f} days ago",
                    "Very new mint: no track record for authorities, holders or liquidity to judge.")
            elif age_days < 30:
                add("low", f"Token mint created {age_days:.1f} days ago",
                    "Young token; due diligence should be stricter than usual.")
        dcount = creator.get("deployer_tx_count_observed")
        if dcount is not None and not creator.get("capped") and dcount < 10:
            add("low", "Deployer wallet has almost no history",
                f"Creation fee-payer {creator.get('deployer')} shows only {dcount} observed transactions — a fresh wallet.")

    # --- Mutable metadata ---
    if metadata and metadata.get("exists") and metadata.get("is_mutable"):
        add("medium", "Token metadata is mutable",
            f"Update authority {metadata.get('update_authority')} can change name/symbol/URI after launch.")

    # --- Wallet clustering / bundling / developer history ---
    if wallet_clusters:
        insider = wallet_clusters.get("insider_share_pct")
        if insider is not None and insider >= 50:
            add("medium", f"Possibly linked wallets hold {insider:.1f}% of supply",
                "Top wallets share funding sources (clusters ≥2 wallets per funder) — correlated control possible; shared exchange funders are a benign alternative explanation.")
        elif insider is not None and insider >= 25:
            add("low", f"Possibly linked wallets hold {insider:.1f}% of supply",
                "Top wallets share funding sources — correlation, not proof of one operator.")
        _bundled = wallet_clusters.get("bundled") or {}
        if (_bundled.get("share_pct") or 0) >= 25:
            add("medium", f"Bundler-like launch: wallets holding {_bundled['share_pct']:.1f}% acquired within {_bundled.get('window_seconds', 120)}s",
                "Coordinated launch-window accumulation pattern among large holders. Token-account creation time is used as an acquisition-time proxy.")
    if developer_history and (developer_history.get("abandoned_count") or 0) >= 2:
        add("medium", f"Developer has {developer_history.get('abandoned_count')} apparently abandoned prior token(s)",
            f"Of {developer_history.get('evaluated_count')} prior tokens checked, {developer_history.get('abandoned_count')} have <$10k tracked pool liquidity (behavior score {developer_history.get('behavior_score')}/100).")
    elif developer_history and (developer_history.get("abandoned_count") or 0) == 1:
        add("low", "Developer has 1 apparently abandoned prior token",
            f"Behavior score {developer_history.get('behavior_score')}/100 based on {developer_history.get('evaluated_count')} prior token(s) checked.")

    # --- Sell-route simulation (Jupiter swap tx simulated on RPC) ---
    if sell_simulation and sell_simulation.get("status") == "ok":
        if sell_simulation.get("ok"):
            add("info", "Sell-route simulation succeeded",
                f"A simulated ${sell_simulation.get('amount_usd_target', 1000):,.0f} Jupiter sell from the largest holder executed in simulation (units consumed {sell_simulation.get('units_consumed')}).")
        else:
            add("medium", "Sell-route simulation reverted",
                f"Simulated Jupiter sell failed: {sell_simulation.get('err')} — possible transfer block/honeypot; investigate before buying.")

    # --- GeckoTerminal intel (keyed CoinGecko onchain info) ---
    if gt_info:
        if gt_info.get("is_honeypot"):
            add("high", "Flagged as honeypot in GeckoTerminal intel",
                "CoinGecko onchain token info reports is_honeypot=true for this token.")
        gt_score = gt_info.get("gt_score")
        if gt_score is not None and gt_score < 50:
            add("low", f"Low GeckoTerminal trust score ({gt_score:.0f}/100)",
                "CoinGecko onchain token info (GT Score) is below 50.")
        dev_hold = gt_info.get("developer_holding_percentage")
        if dev_hold is not None and dev_hold >= 30:
            add("medium", f"Developer holds {dev_hold:.1f}% of supply",
                "Developer/team wallet concentration from CoinGecko onchain token info.")

    # --- Jupiter exit slippage ($1,000 sell simulation via quote) ---
    if exit_slippage and exit_slippage.get("status") == "ok":
        impact = exit_slippage.get("price_impact_pct")
        gap = exit_slippage.get("gap_pct")
        if impact is not None and impact >= 10:
            add("high", f"Jupiter $1,000 exit impact {impact:.2f}%",
                "A $1,000 sale routed via Jupiter moves the price by 10%+ — exits are expensive/fragile.")
        elif impact is not None and impact >= 3:
            add("medium", f"Jupiter $1,000 exit impact {impact:.2f}%",
                "A $1,000 sale routed via Jupiter moves the price materially.")
        if gap is not None and gap >= 5 and (impact is None or impact < 3):
            add("medium", f"Jupiter $1,000 exit is {gap:.1f}% below spot value",
                "Quote output trails CoinGecko spot value after route/pool costs.")

    if pools_checked and not pools:
        add("medium", "No DEX pools found for this token",
            "No tracked DEX liquidity from CoinGecko/GeckoTerminal — exits may be impossible or via unknown venues.")

    if not flags:
        add("info", "No rule-based flags triggered",
            "Absence of flags is not a safety guarantee; this heuristic is limited.")
    return flags


_LEVEL_POINTS = {"high": 25, "medium": 10, "low": 3, "info": 0}


def risk_score(flags):
    # Graded flags carry explicit "points"; others use level weights.
    # Rounded to int only at the end (component granularity preserved in sum).
    score = int(round(min(100, sum(
        f.get("points", _LEVEL_POINTS.get(f["level"], 0)) for f in flags))))
    if score < 20:
        band = "Low"
    elif score < 50:
        band = "Medium"
    else:
        band = "High"
    return score, band


def parse_gt_public_info(payload):
    """GT intel from GeckoTerminal's public token endpoint (keyless)."""
    attrs = (((payload or {}).get("data") or {}).get("attributes") or {})
    is_honeypot = attrs.get("is_honeypot")
    return {
        "gt_score": _to_float(attrs.get("gt_score")),
        "is_honeypot": is_honeypot if isinstance(is_honeypot, bool) else None,
        "developer_holding_percentage": _to_float(attrs.get("developer_holding_percentage")),
        "holders": attrs.get("holders") if isinstance(attrs.get("holders"), (int, float)) else None,
        "source": "GeckoTerminal public API",
    }


def parse_gt_info(payload):
    """GeckoTerminal intel from CoinGecko onchain token info (keyed path)."""
    attrs = (((payload or {}).get("data") or {}).get("attributes") or {})
    is_honeypot = attrs.get("is_honeypot")
    return {
        "gt_score": _to_float(attrs.get("gt_score") if attrs.get("gt_score") is not None else attrs.get("trust_score")),
        "is_honeypot": is_honeypot if isinstance(is_honeypot, bool) else None,
        "developer_holding_percentage": _to_float(attrs.get("developer_holding_percentage")),
        "holders": attrs.get("holders") if isinstance(attrs.get("holders"), (int, float)) else None,
        "source": "CoinGecko onchain info",
    }


class JupiterClient:
    """Read-only Jupiter v6 quotes (no swap construction, no signing)."""

    BASE = "https://quote-api.jup.ag/v6"

    def __init__(self):
        self.provenance = []

    def quote_raw(self, input_mint, output_mint, amount_raw):
        params = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": int(amount_raw),
            "slippageBps": 100,
        }
        url = f"{self.BASE}/quote?{urllib.parse.urlencode(params)}"
        try:
            payload = http_json(url, timeout=4, retries=0)
        except ApiError:
            self.provenance.append({"source": "jupiter", "endpoint": "/quote", "cached": False,
                                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            raise
        self.provenance.append({"source": "jupiter", "endpoint": "/quote", "cached": False,
                                "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        return payload

    def quote(self, input_mint, output_mint, amount_raw):
        return parse_jupiter_quote(self.quote_raw(input_mint, output_mint, amount_raw))

    def swap_transaction(self, quote_payload, user_pubkey):
        """Build the unsigned Jupiter swap transaction (base64) for simulation."""
        try:
            resp = http_json(
                f"{self.BASE}/swap", method="POST",
                body={"quoteResponse": quote_payload, "userPublicKey": user_pubkey,
                      "wrapAndUnwrapSol": True},
                timeout=10, retries=0,
            )
        except ApiError:
            self.provenance.append({"source": "jupiter", "endpoint": "/swap", "cached": False,
                                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            raise
        self.provenance.append({"source": "jupiter", "endpoint": "/swap", "cached": False,
                                "at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
        return resp.get("swapTransaction") if isinstance(resp, dict) else None


def parse_jupiter_quote(payload):
    payload = payload or {}
    return {
        "out_amount": payload.get("outAmount"),
        "price_impact_pct": _to_float(payload.get("priceImpactPct")),
        "route_steps": len(payload.get("routePlan") or []),
    }


def parse_simulation_result(payload):
    value = (((payload or {}).get("result") or {}).get("value") or {})
    err = value.get("err") if isinstance(value, dict) else None
    return {"ok": err is None, "err": str(err) if err else None,
            "units_consumed": value.get("unitsConsumed") if isinstance(value, dict) else None}


def _parse_funding_source(tx, payer):
    """First incoming SOL transfer to payer in a jsonParsed transaction."""
    meta = (tx or {}).get("meta") or {}
    message = ((tx or {}).get("transaction") or {}).get("message") or {}

    def scan(instructions):
        for ix in instructions or []:
            parsed = (ix or {}).get("parsed") or {}
            info = parsed.get("info") or {}
            if parsed.get("type") == "transfer" and info.get("destination") == payer:
                if info.get("source") == payer:
                    continue  # self-transfer is not funding
                return {"funding_source": info.get("source"),
                        "funding_lamports": info.get("lamports"),
                        "funding_at": tx.get("blockTime")}
            if parsed.get("type") == "createAccount" and info.get("newAccount") == payer:
                if info.get("source") == payer:
                    continue
                return {"funding_source": info.get("source"),
                        "funding_lamports": info.get("lamports"),
                        "funding_at": tx.get("blockTime")}
        return {}

    found = scan(message.get("instructions"))
    if not found:
        for group in meta.get("innerInstructions") or []:
            found = scan((group or {}).get("instructions"))
            if found:
                break
    return found or {}


def _write_env_keys(path, updates):
    """Persist non-empty KEY=VALUE updates to a .env file (blank = keep existing).

    Returns the applied {key: value} dict (callers may store in os.environ;
    values must never be rendered back into pages).
    """
    lines = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    applied = {}
    for key, value in (updates or {}).items():
        value = (value or "").strip()
        if not value:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+", value):
            continue  # reject newline/whitespace injection into .env
        applied[key] = value
        prefix = f"{key}="
        replaced = False
        for i, line in enumerate(lines):
            if line.startswith(prefix):
                lines[i] = f"{prefix}{value}"
                replaced = True
                break
        if not replaced:
            lines.append(f"{prefix}{value}")
    if applied:
        tmp_path = f"{path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp_path, path)  # atomic: never a half-written .env
    return applied


def ai_investigate(report, question, env=None):
    """AI-grounded answer from report fields only. None when no key/fails.

    Providers tried in order: Anthropic (Messages API), OpenAI, OpenRouter
    (chat-completions compatible). Callers fall back to the deterministic
    investigate() on None — AI output is always grounded in the same report
    JSON passed here, never free-form invention.
    """
    env = os.environ if env is None else env
    anthropic_key = (env.get("ANTHROPIC_API_KEY") or "").strip()
    openai_key = (env.get("OPENAI_API_KEY") or "").strip()
    openrouter_key = (env.get("OPENROUTER_API_KEY") or "").strip()
    if not (anthropic_key or openai_key or openrouter_key):
        return None
    snap = report.get("snapshot") or {}
    ctx = {
        "token": snap.get("name"), "symbol": snap.get("symbol"),
        "score": report.get("score"), "band": report.get("band"),
        "confidence": report.get("score_confidence"),
        "completeness": report.get("data_completeness"),
        "price_usd": snap.get("price_usd"), "market_cap_usd": snap.get("market_cap_usd"),
        "flags": report.get("flags") or [],
        "concentration": report.get("concentration"),
        "wallet_clusters": {"insider_share_pct": (report.get("wallet_clusters") or {}).get("insider_share_pct"),
                            "linked_to_deployer": (report.get("wallet_clusters") or {}).get("linked_to_deployer")},
        "creator": {k: (report.get("creator") or {}).get(k)
                    for k in ("known", "deployer", "deployer_tx_count_observed", "funding_source")},
        "developer_history": {k: (report.get("developer_history") or {}).get(k)
                              for k in ("verified_count", "abandoned_count", "behavior_score")},
        "pools_total_reserve_usd": report.get("total_pool_reserve_usd"),
        "liquidity_stress": report.get("liquidity_stress"),
        "scam_patterns_matched": [p["name"] for p in ((report.get("scam_patterns") or {}).get("patterns") or [])
                                  if p.get("matched")],
        "sell_simulation": report.get("sell_simulation"),
        "mint": {"mint_authority": (report.get("mint") or {}).get("mint_authority"),
                 "freeze_authority": (report.get("mint") or {}).get("freeze_authority"),
                 "extensions": [e.get("name") for e in ((report.get("mint") or {}).get("extensions") or [])]},
    }
    _ai_start = time.time()

    def _ai_timeout():
        remaining = 12 - (time.time() - _ai_start)
        return max(2, min(8, int(remaining))) if remaining > 2 else None

    system = ("You are a grounded token-safety investigator. Answer ONLY from the report JSON "
              "provided. Cite exact numbers from it. If data is missing, say unavailable. "
              "Never invent figures, holders, or history. Keep it under 180 words. Not financial advice.")
    user_msg = f"Report:\n{json.dumps(ctx, default=str)[:6000]}\n\nQuestion: {question}"
    if anthropic_key:
        _to = _ai_timeout()
        if _to is None:
            return None
        try:
            resp = http_json(
                "https://api.anthropic.com/v1/messages", method="POST",
                headers={"x-api-key": anthropic_key, "anthropic-version": "2023-06-01"},
                body={"model": env.get("ANTHROPIC_MODEL") or "claude-sonnet-4-5",
                      "max_tokens": 600, "system": system,
                      "messages": [{"role": "user", "content": user_msg}]},
                timeout=_to, retries=0)
            texts = [c.get("text", "") for c in (resp.get("content") or [])
                     if isinstance(c, dict) and c.get("type") == "text"]
            joined = "".join(texts).strip()
            if joined:
                return f"AI (Anthropic): {joined}"
        except Exception:
            pass
    for label, key, url, model in (
        ("OpenAI", openai_key, "https://api.openai.com/v1/chat/completions",
         env.get("OPENAI_MODEL") or "gpt-4o-mini"),
        ("OpenRouter", openrouter_key, "https://openrouter.ai/api/v1/chat/completions",
         env.get("OPENROUTER_MODEL") or "openai/gpt-4o-mini"),
    ):
        if not key:
            continue
        _to = _ai_timeout()
        if _to is None:
            break
        try:
            resp = http_json(
                url, method="POST", headers={"Authorization": f"Bearer {key}"},
                body={"model": model, "temperature": 0.2,
                      "messages": [{"role": "system", "content": system},
                                   {"role": "user", "content": user_msg}]},
                timeout=_to, retries=0)
            choices = resp.get("choices") or []
            text = (((choices[0] or {}).get("message") or {}).get("content") or "").strip() if choices else ""
            if text:
                return f"AI ({label}): {text}"
        except Exception:
            continue
    return None


def _sell_simulation(report, sol_client, deadline_ts=None):
    """Simulate a $1,000 Jupiter sell from the largest holder (sigVerify off).

    Detects sell-side transfer blocks/honeypots that quotes alone miss.
    Best-effort: any failure returns {"status": "unavailable", ...}.
    """
    snap = report.get("snapshot") or {}
    mint_block = report.get("mint") or {}
    price = _to_float(snap.get("price_usd"))
    mint = snap.get("solana_mint")
    decimals = mint_block.get("decimals")
    accounts = report.get("largest_accounts") or []
    # Sell FROM a wallet-classified holder only — simulating from a pool-vault
    # PDA would fabricate a revert (false honeypot signal) on healthy tokens.
    wallet_accounts = [a for a in accounts
                       if a.get("classification") == "wallet" and a.get("owner")]
    holder = wallet_accounts[0] if wallet_accounts else {}
    owner = holder.get("owner")
    holder_ui = _to_float(holder.get("ui_amount"))
    if not price or not mint or decimals is None or not owner:
        return {"status": "unavailable",
                "note": "needs price, mint decimals and a wallet-classified large holder"}
    jup = JupiterClient()
    try:
        if deadline_ts is not None and time.time() > deadline_ts:
            return {"status": "unavailable", "note": "skipped: deadline budget reached",
                    "_provenance": jup.provenance}
        target_ui = 1000.0 / price
        if holder_ui:
            target_ui = min(target_ui, holder_ui * 0.25)
        amount_raw = int(target_ui * (10 ** int(decimals)))
        if amount_raw < 1:
            return {"status": "unavailable", "note": "sell amount below 1 raw unit",
                    "_provenance": jup.provenance}
        actual_usd = round(amount_raw / (10 ** int(decimals)) * price, 2)
        quote_payload = jup.quote_raw(mint, SOL_MINT, amount_raw)
        if deadline_ts is not None and time.time() > deadline_ts:
            return {"status": "unavailable", "note": "skipped: deadline budget reached",
                    "_provenance": jup.provenance}
        tx_b64 = jup.swap_transaction(quote_payload, owner)
        if deadline_ts is not None and time.time() > deadline_ts:
            return {"status": "unavailable", "note": "skipped: deadline budget reached",
                    "_provenance": jup.provenance}
        if not tx_b64:
            return {"status": "unavailable", "note": "Jupiter returned no swap transaction",
                    "_provenance": jup.provenance}
        if deadline_ts is not None and time.time() > deadline_ts:
            return {"status": "unavailable", "note": "skipped: deadline budget reached",
                    "_provenance": jup.provenance}
        _sim_timeout = 10
        if deadline_ts is not None:
            _sim_timeout = max(2, min(10, int(deadline_ts - time.time())))
        sim = sol_client.rpc("simulateTransaction",
                             [tx_b64, {"sigVerify": False, "replaceRecentBlockhash": True}],
                             timeout=_sim_timeout, retries=0)
        parsed = parse_simulation_result(sim)
        return {"status": "ok", "amount_usd_target": actual_usd, "holder": owner,
                "price_impact_pct": _to_float(quote_payload.get("priceImpactPct")),
                "_provenance": jup.provenance, **parsed}
    except Exception as exc:
        return {"status": "unavailable", "note": f"{type(exc).__name__}: {exc}",
                "_provenance": jup.provenance}


def jupiter_quote_for_trade(report, trade_size_usd):
    """Best-effort live Jupiter quote for the guard. None when unavailable."""
    snap = report.get("snapshot") or {}
    price = _to_float(snap.get("price_usd"))
    mint = snap.get("solana_mint") or (report.get("mint") or {}).get("mint")
    decimals = (report.get("mint") or {}).get("decimals")
    size = _to_float(trade_size_usd)
    if not price or not mint or decimals is None or not size or size <= 0:
        return None
    try:
        amount_raw = int((size / price) * (10 ** int(decimals)))
        if amount_raw < 1:
            return None
        return JupiterClient().quote(mint, SOL_MINT, amount_raw)
    except Exception:
        return None


def evaluate_price_guard(report, quoted_price_usd, trade_size_usd,
                         max_deviation_pct=2.0, max_impact_pct=3.0, side="buy",
                         jupiter_quote=None):
    """Pre-trade swap guard: quoted execution price vs grounded reference.

    Deterministic math only: deviation vs CoinGecko spot, estimated impact
    from the deepest tracked pool (constant-product approximation), and the
    structural flags already in the report. Never returns ALLOW when the
    reference price or pool depth is unknown.
    """
    snap = report.get("snapshot", {}) or {}
    spot = _to_float(snap.get("price_usd"))
    quoted = _to_float(quoted_price_usd)
    size = _to_float(trade_size_usd) or 0.0
    pools = report.get("pools") or []
    # Pool reserve_usd is TOTAL two-sided value; token-side depth is ~half
    # for balanced pools. Documented approximation — labelled as estimate.
    depth = (max((p.get("reserve_usd") or 0 for p in pools), default=0) or 0) / 2 or None
    reasons = []

    def _finite(v):
        return isinstance(v, (int, float)) and v == v and v not in (float("inf"), float("-inf"))

    invalid = not (_finite(spot) and _finite(quoted) and _finite(size)) or quoted <= 0 or size <= 0
    if quoted is not None and quoted <= 0:
        reasons.append("quoted price must be positive")
    if size <= 0:
        reasons.append("trade size must be positive")
    deviation_pct = None
    impact_pct = None
    max_safe_usd = None
    if spot and quoted:
        # Signed ADVERSE deviation only: for a buy, quoted ABOVE spot is bad
        # (a bargain quote below spot must never BLOCK); mirror for sells.
        adverse = (quoted - spot) / spot * 100 if side != "sell" else (spot - quoted) / spot * 100
        deviation_pct = round(adverse, 3)
    else:
        reasons.append("reference/quote price unavailable — cannot verify execution price")
    if depth and size > 0:
        impact_pct = round(size / (depth + size) * 100, 3)
        if 0 < max_impact_pct < 100:
            max_safe_usd = round(depth * (max_impact_pct / 100) / (1 - max_impact_pct / 100), 2)
    mint = report.get("mint") or {}
    high_flags = [f for f in report.get("flags", []) if f.get("level") == "high"]
    freeze_active = bool(mint.get("freeze_authority"))
    if deviation_pct is not None and deviation_pct > max_deviation_pct:
        reasons.append(f"adverse quote deviation {deviation_pct:.2f}% vs CoinGecko spot (limit {max_deviation_pct}%, side={side})")
    if impact_pct is not None and impact_pct > max_impact_pct:
        reasons.append(f"estimated price impact {impact_pct:.2f}% at ${size:,.0f} vs deepest pool (limit {max_impact_pct}%)")
    if not depth:
        reasons.append("no tracked pool depth — slippage cannot be estimated")
    if freeze_active:
        reasons.append("freeze authority is ACTIVE on this mint")
    for flag in high_flags:
        reasons.append(f"high-severity flag: {flag.get('title')}")
    if report.get("band") in ("Medium", "High"):
        reasons.append(f"token risk band is {report.get('band')} (score {report.get('score')}) — caution advised")
    jupiter_impact = (jupiter_quote or {}).get("price_impact_pct") if isinstance(jupiter_quote, dict) else None
    if jupiter_impact is not None:
        reasons.append(f"Jupiter live quote impact {jupiter_impact:.2f}% at ${size:,.0f}")

    if invalid or (deviation_pct is not None and deviation_pct > 10) \
            or (impact_pct is not None and impact_pct > 10) \
            or (jupiter_impact is not None and jupiter_impact >= 10) \
            or freeze_active or high_flags:
        verdict = "BLOCK"
    elif deviation_pct is None or depth is None \
            or (deviation_pct is not None and deviation_pct > max_deviation_pct) \
            or (impact_pct is not None and impact_pct > max_impact_pct) \
            or (jupiter_impact is not None and jupiter_impact >= 3) \
            or report.get("band") == "High":
        verdict = "WARN"
    else:
        verdict = "ALLOW"
        reasons.append("quote within tolerance of reference price and pool depth")
    return {
        "verdict": verdict,
        "spot_usd": spot,
        "quoted_usd": quoted,
        "trade_size_usd": size,
        "deviation_pct": deviation_pct,
        "estimated_impact_pct": impact_pct,
        "token_side_depth_usd": depth,
        "deepest_pool_reserve_usd": (depth * 2 if depth else None),
        "side": side,
        "jupiter": jupiter_quote,
        "citations": [f"CoinGecko spot price_usd={spot}", f"deepest pool reserve_usd≈{depth * 2 if depth else None} (token-side est. {depth})"]
        + ([f"Jupiter quote priceImpactPct={jupiter_impact}"] if jupiter_impact is not None else []),
        "max_safe_trade_usd": max_safe_usd,
        "reasons": reasons,
        "score": report.get("score"),
        "band": report.get("band"),
    }


def cluster_by_funder(accounts_with_funder, supply_ui, token_created_ts=None):
    """Group wallet holders by shared funding source (>=2 wallets = cluster).

    Correlation, not proof: shared funders can mean one entity OR a common
    exchange/CEX withdrawal wallet. Always rendered with that caveat.
    """
    groups = {}
    for acct in accounts_with_funder or []:
        funder = acct.get("funding_source")
        if funder:
            groups.setdefault(funder, []).append(acct)
    clusters = []
    infra_clusters = []
    insider_ui = 0.0
    for funder, members in groups.items():
        if len(members) < 2:
            continue
        ui_sum = sum(a.get("ui_amount") or 0 for a in members)
        entry = {
            "funder": funder,
            "wallets": [m.get("owner") for m in members],
            "share_pct": round(ui_sum / supply_ui * 100, 2) if supply_ui else None,
        }
        # Infra funders (funded wallets long before this token existed, or
        # funding spread over >30 days like an exchange hot wallet) are
        # excluded from insider share.
        ats = [m.get("funding_at") for m in members if m.get("funding_at")]
        entry["_earliest_funding_at"] = min(ats) if ats else None
        if ats and token_created_ts and min(ats) < token_created_ts - 30 * 86400:
            infra_clusters.append(entry)
            continue
        if ats and max(ats) - min(ats) > 30 * 86400:
            infra_clusters.append(entry)
            continue
        insider_ui += ui_sum
        clusters.append(entry)
    clusters.sort(key=lambda c: c["share_pct"] or 0, reverse=True)
    return {
        "clusters": clusters,
        "infra_clusters": infra_clusters,
        "insider_share_pct": round(insider_ui / supply_ui * 100, 2) if supply_ui else None,
        "linked_to_deployer": [],
    }


def bundled_share(acquired, supply_ui, window_seconds=120):
    """Max supply share acquired inside any `window_seconds` sliding window.

    acquired: [(wallet_address, ui_amount, block_time)] — coordinated
    launch-window buying (bundlers) shows up as a tight time cluster.
    """
    points = sorted(
        [(a, ui or 0, ts) for a, ui, ts in (acquired or []) if ts is not None],
        key=lambda x: x[2],
    )
    if not points or not supply_ui:
        return None
    best_share, best_wallets = 0.0, []
    for i, (_, _, ts) in enumerate(points):
        window = [p for p in points[i:] if p[2] - ts <= window_seconds]
        share = sum(p[1] for p in window) / supply_ui * 100
        if share > best_share:
            best_share, best_wallets = share, [p[0] for p in window]
    if best_share <= 0:
        return None
    return {"share_pct": round(best_share, 2), "wallets": best_wallets,
            "window_seconds": window_seconds}


def liquidity_stress(report):
    """Simulate top wallet holders selling into tracked pools (CPMM approx)."""
    snap = report.get("snapshot") or {}
    price = _to_float(snap.get("price_usd"))
    total_reserve = report.get("total_pool_reserve_usd")
    if not price or not total_reserve:
        return None
    depth_token_side = total_reserve / 2  # balanced-pool approximation, labelled
    accounts = [a for a in (report.get("largest_accounts") or [])
                if a.get("classification") == "wallet"]
    accounts.sort(key=lambda a: a.get("ui_amount") or 0, reverse=True)
    scenarios = []
    _sizes = []
    for _n in (5, 10, 20):
        _c = min(_n, len(accounts))
        if _c and _c not in _sizes:
            _sizes.append(_c)
    for n in _sizes:
        members = accounts[:n]
        if not members:
            continue
        sell_ui = sum(a.get("ui_amount") or 0 for a in members)
        sell_usd = sell_ui * price
        impact = sell_usd / (depth_token_side + sell_usd) * 100 if depth_token_side else None
        scenarios.append({
            "sellers": f"top{len(members)} wallets",
            "sell_usd": round(sell_usd, 2),
            "est_impact_pct": round(impact, 2) if impact is not None else None,
        })
    return {
        "depth_token_side_usd": round(depth_token_side, 2),
        "absorb_10pct_usd": round(depth_token_side / 9, 2) if depth_token_side else None,
        "scenarios": scenarios,
    }


def scam_patterns(report):
    """Deterministic pattern library over report fields (evidence per pattern)."""
    snap = report.get("snapshot") or {}
    mint = report.get("mint") or {}
    pools = report.get("pools") or []
    conc = report.get("concentration") or {}
    clusters = report.get("wallet_clusters") or {}
    metadata = report.get("metadata") or {}
    total_reserve = report.get("total_pool_reserve_usd")
    fdv, mcap = snap.get("fdv_usd"), snap.get("market_cap_usd")
    total_vol = sum(p.get("volume24h_usd") or 0 for p in pools)
    turnover = (total_vol / total_reserve) if total_reserve else None
    patterns = [
        ("Authority-retained launch",
         bool(mint.get("mint_authority") or mint.get("freeze_authority")),
         f"mint authority={mint.get('mint_authority')} freeze={mint.get('freeze_authority')}"),
        ("Insider-heavy distribution",
         (clusters.get("insider_share_pct") or 0) >= 25 or (conc.get("wallet_top10_pct") or 0) >= 50,
         f"cluster insider share={clusters.get('insider_share_pct')}% wallet-top10={conc.get('wallet_top10_pct')}%"),
        ("Thin exit liquidity",
         bool(report.get("pools_checked")) and total_reserve is not None and total_reserve < 100_000,
         f"tracked pool reserves=${total_reserve:,.0f}" if total_reserve is not None else "checked, none found"),
        ("Mutable metadata",
         bool(metadata.get("exists") and metadata.get("is_mutable")),
         f"update authority={metadata.get('update_authority')}"),
        ("Dilution overhang",
         bool(fdv and mcap and fdv / mcap >= 3),
         f"FDV/mcap={fdv / mcap:.1f}x" if fdv and mcap else "n/a"),
        ("Wash-suspect trading",
         bool(turnover is not None and turnover >= 5),
         f"24h volume/reserves={turnover:.1f}x" if turnover is not None else "n/a"),
    ]
    matched = [p for p in patterns if p[1]]
    return {
        "matched_count": len(matched),
        "total": len(patterns),
        "patterns": [{"name": n, "matched": bool(m), "evidence": e} for n, m, e in patterns],
    }


def token_timeline(report):
    """Lifecycle events from report timestamps (creation, first pool, ATH)."""
    import datetime as _dt

    events = []
    creator = report.get("creator") or {}
    if creator.get("creation_block_time"):
        events.append((creator["creation_block_time"], "Token created",
                       f"by {creator.get('deployer') or 'unknown deployer'}"))
    pools = [p for p in (report.get("pools") or []) if p.get("created_at")]
    if pools:
        first = min(pools, key=lambda p: str(p["created_at"]))
        try:
            ts = _dt.datetime.fromisoformat(str(first["created_at"]).replace("Z", "+00:00")).timestamp()
            events.append((ts, "First tracked pool", str(first.get("name"))))
        except ValueError:
            pass
    snap = report.get("snapshot") or {}
    if snap.get("ath_date"):
        try:
            ts = _dt.datetime.fromisoformat(str(snap["ath_date"]).replace("Z", "+00:00")).timestamp()
            events.append((ts, "All-time high", _fmt_usd(snap.get("ath_usd"))))
        except ValueError:
            pass
    events.sort(key=lambda e: e[0])
    return [
        {"when": _dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
         "label": label, "detail": detail}
        for ts, label, detail in events
    ]


def investigate(report, question):
    """Deterministic investigator: answers ONLY from report fields, with values."""
    snap = report.get("snapshot") or {}
    name = snap.get("name") or report.get("query") or "this token"
    q = str(question or "").lower()
    score, band = report.get("score"), report.get("band")
    base = (f"Score {score}/100 ({band}) for {name}. "
            f"Data completeness: {(report.get('data_completeness') or {}).get('sections_present')}/"
            f"{(report.get('data_completeness') or {}).get('sections_total')} sections.")

    def top_flags(n=3):
        return "; ".join(f"{f.get('level')}: {f.get('title')}" for f in (report.get("flags") or [])[:n]) or "none"

    if re.search(r"\b(deployer|developer|creator|created|funded|funding|launched)\b", q):
        creator = report.get("creator") or {}
        dev = report.get("developer_history") or {}
        if creator.get("known"):
            ans = (f"Deployer is {creator.get('deployer')}, creation tx {creator.get('creation_signature')}, "
                   f"{creator.get('deployer_tx_count_observed')} signer transactions observed")
            if creator.get("funding_source"):
                ans += f"; deployer was funded by {creator['funding_source']}"
            if dev:
                ans += (f". Developer history: {dev.get('evaluated_count')} prior token(s) evaluated, "
                        f"{dev.get('abandoned_count')} appear abandoned, behavior score {dev.get('behavior_score')}/100.")
            return ans + ". " + base
        return ("Creator cannot be traced from public RPC within tracing caps for this token "
                "(heavily traded mint history). " + base)
    if re.search(r"\b(cluster|clusters|insider|linked|bundle|bundled|bundler|same person|connected)\b", q):
        clusters = report.get("wallet_clusters") or {}
        bundled = clusters.get("bundled") or {}
        return (f"Possibly-linked wallets (shared funding source) hold {clusters.get('insider_share_pct')}% of supply "
                f"across {len(clusters.get('clusters') or [])} clusters; bundled launch-window share: "
                f"{bundled.get('share_pct')}%. Shared funding is a correlation (common exchange funders exist), "
                "not proof of one operator. " + base)
    if re.search(r"\b(who owns|who holds|largest holder|concentration|holders hold|owns most)\b", q):
        conc = report.get("concentration") or {}
        return (f"Raw top-10 token accounts hold {conc.get('top10_pct')}% of supply; "
                f"wallet-classified top-10 share is {conc.get('wallet_top10_pct')}% "
                f"(source: {report.get('concentration_source') or 'n/a'}). " + base)
    if re.search(r"\b(liquid\w*|exit|pool|absorb)\b|sell pressure", q):
        stress = report.get("liquidity_stress") or {}
        scen = "; ".join(f"{s['sellers']} sell ${s['sell_usd']:,.0f} ≈ {s['est_impact_pct']}% impact"
                         for s in (stress.get("scenarios") or []))
        return (f"Tracked pool reserves ${report.get('total_pool_reserve_usd')}. Stress: {scen or 'unavailable'}. "
                f"Pools can absorb ~${stress.get('absorb_10pct_usd')} before ~10% impact (estimate). " + base)
    if re.search(r"\b(pattern|patterns|scam|similar)\b", q):
        pats = report.get("scam_patterns") or {}
        matched = [p["name"] for p in (pats.get("patterns") or []) if p.get("matched")]
        return (f"Matches {pats.get('matched_count')}/{pats.get('total')} known scam-pattern characteristics: "
                f"{'; '.join(matched) or 'none'}. Pattern matching is heuristic correlation, not a verdict. " + base)
    if not re.search(r"\b(dangerous|danger|red flag|why|safe|risk|concern)\b", q):
        return ("I can only answer from this report's evidence — try asking about the developer, "
                "holder clusters, liquidity, scam patterns, or the biggest red flags. " + base)
    # default: biggest red flags / why dangerous / safe?
    return f"Biggest signals: {top_flags()}. {base}"


def summarize_transaction(payload):
    """Human summary of a jsonParsed getTransaction payload (tx forensics)."""
    result = payload or {}
    meta = result.get("meta") or {}
    tx = result.get("transaction") or {}
    message = tx.get("message") or {}
    keys = []
    for k in message.get("accountKeys") or []:
        keys.append(k.get("pubkey") if isinstance(k, dict) else str(k))
    programs = []
    transfers = []

    def scan(instructions):
        for ix in instructions or []:
            prog = (ix or {}).get("program")
            if prog and prog not in programs:
                programs.append(prog)
            parsed = (ix or {}).get("parsed") or {}
            # System-program transfers carry lamports; SPL token transfers use
            # tokenAmount instead (already covered by balance-change deltas).
            if (ix or {}).get("program") == "system" and parsed.get("type") == "transfer":
                info = parsed.get("info") or {}
                transfers.append({"source": info.get("source"),
                                  "destination": info.get("destination"),
                                  "lamports": info.get("lamports")})

    scan(message.get("instructions"))
    for group in meta.get("innerInstructions") or []:
        scan((group or {}).get("instructions"))

    def _bal_map(balances):
        out = {}
        for bal in balances or []:
            idx = bal.get("accountIndex")
            acct = keys[idx] if isinstance(idx, int) and 0 <= idx < len(keys) else str(idx)
            out[(acct, bal.get("mint"))] = _to_float(bal.get("uiTokenAmount", {}).get("uiAmount")) or 0.0
        return out

    pre, post = _bal_map(meta.get("preTokenBalances")), _bal_map(meta.get("postTokenBalances"))
    changes = []
    for key in sorted(set(pre) | set(post)):
        delta = round(post.get(key, 0.0) - pre.get(key, 0.0), 10)
        if delta:
            changes.append({"account": key[0], "mint": key[1],
                            "pre_ui": pre.get(key, 0.0), "post_ui": post.get(key, 0.0), "delta_ui": delta})
    return {
        "slot": result.get("slot"),
        "block_time": result.get("blockTime"),
        "fee_lamports": meta.get("fee"),
        "fee_payer": meta.get("feePayer") or (keys[0] if keys else None),
        "error": str(meta.get("err")) if meta.get("err") else None,
        "programs": programs,
        "system_transfers": transfers,
        "token_balance_changes": changes,
        "instruction_count": len(message.get("instructions") or []),
    }


_TOKEN_LIST_CACHE = {"at": 0.0, "by_mint": {}}


def _solana_token_list():
    """CoinGecko Solana token list (mint -> {name, symbol}), TTL-cached 1h."""
    if _TOKEN_LIST_CACHE["by_mint"] and time.time() - _TOKEN_LIST_CACHE["at"] < 3600:
        return _TOKEN_LIST_CACHE["by_mint"]
    data = http_json("https://tokens.coingecko.com/solana/all.json", timeout=15, retries=1)
    by_mint = {
        t.get("address"): t for t in (data.get("tokens") or [])
        if isinstance(t, dict) and t.get("address")
    }
    _TOKEN_LIST_CACHE.update({"at": time.time(), "by_mint": by_mint})
    return by_mint


def _developer_history(report, cg_client, sol_client, deadline_ts=None):
    """Previous launches by the same deployer wallet (best-effort, capped).

    Attribution is VERIFIED per candidate: only holdings whose mint creation
    transaction fee-payer == deployer count as prior launches. The rest are
    listed as held-but-unverified and never affect score/flags (airdropped
    dust must not punish a deployer).
    """
    creator = report.get("creator") or {}
    deployer = creator.get("deployer")
    if not creator.get("known") or not deployer:
        return None
    try:
        holdings = sol_client.wallet_holdings(deployer)
    except Exception:
        return {"deployer": deployer, "previous_tokens": [], "evaluated_count": 0,
                "verified_count": 0, "held_unverified_count": 0,
                "abandoned_count": 0, "behavior_score": None, "note": "holdings lookup failed"}
    current_mint = (report.get("snapshot") or {}).get("solana_mint") or report.get("query")
    previous = []
    verified_abandoned = 0
    verified_count = 0
    checks = 0
    for holding in holdings:
        if holding.get("mint") == current_mint:
            continue
        if len(previous) >= 5:
            break
        if deadline_ts is not None and time.time() > deadline_ts:
            break
        if deadline_ts is not None and time.time() > deadline_ts:
            break
        entry = {"mint": holding.get("mint"), "ui_amount": holding.get("ui_amount"),
                 "name": None, "symbol": None, "price_usd": None, "market_cap_usd": None,
                 "pool_reserve_usd": None, "abandoned": False, "verified_launch": False}
        # Creator verification: mint creation tx fee-payer must be the deployer.
        if checks < 3:
            checks += 1
            try:
                _sigs, _reached = sol_client.signatures_paged(
                    holding["mint"], max_pages=1, limit=100)
                if _reached and _sigs:
                    _tx = sol_client.rpc(
                        "getTransaction",
                        [_sigs[-1]["signature"],
                         {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
                    ).get("result") or {}
                    _meta = _tx.get("meta") or {}
                    _keys = ((_tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
                    _first = _keys[0] if _keys else None
                    _fee_payer = _meta.get("feePayer") or (
                        _first.get("pubkey") if isinstance(_first, dict) else _first)
                    entry["verified_launch"] = (_fee_payer == deployer)
            except Exception:
                entry["verified_launch"] = False
        if deadline_ts is not None and time.time() > deadline_ts:
            previous.append(entry)
            break
        try:
            snap = extract_snapshot(cg_client.coin_by_contract("solana", holding["mint"]))
            entry.update({"name": snap.get("name"), "symbol": snap.get("symbol"),
                          "price_usd": snap.get("price_usd"),
                          "market_cap_usd": snap.get("market_cap_usd")})
        except Exception:
            pass
        try:
            pools = GeckoTerminalClient().top_pools(holding["mint"], limit=1)
            entry["pool_reserve_usd"] = pools[0].get("reserve_usd") if pools else 0
        except Exception:
            entry["pool_reserve_usd"] = None
        if entry["pool_reserve_usd"] is not None and entry["pool_reserve_usd"] < 10000:
            entry["abandoned"] = True
        if entry["verified_launch"]:
            verified_count += 1
            if entry["abandoned"]:
                verified_abandoned += 1
        previous.append(entry)
    behavior_score = None
    if verified_count:
        # Deterministic, verified-only: abandonment dominates; repeat
        # verified launches add a small history penalty. Higher = healthier.
        behavior_score = max(0, min(100, round(
            100 - (verified_abandoned / verified_count) * 70 - min(verified_count, 5) * 2)))
    return {"deployer": deployer, "previous_tokens": previous,
            "evaluated_count": verified_count,
            "verified_count": verified_count,
            "held_unverified_count": len(previous) - verified_count,
            "abandoned_count": verified_abandoned,
            "behavior_score": behavior_score}


def build_wallet_report(wallet_address, cg_client, sol_client, max_full=5, days=7):
    """Wallet-aware check: holdings list + full diligence on the largest few.

    Sorting for 'largest' uses raw uiAmount (incomparable across tokens);
    evaluated rows carry their own score/price so ranking stays honest.
    """
    holdings = sol_client.wallet_holdings(wallet_address)
    for holding in holdings:
        holding.update({"evaluated": False, "score": None, "band": None, "symbol": None,
                        "name": None, "price_usd": None, "error": None})
    # Rank by estimated USD value (batched CG simple prices): ranking by raw
    # uiAmount across tokens is meaningless (dust tokens dwarf SOL value).
    prices = {}
    _priority_mints = [SOL_MINT, USDC_MINT, USDT_MINT]
    _mints = ([h["mint"] for h in holdings if h.get("mint") in _priority_mints]
              + [h["mint"] for h in holdings if h.get("mint") and h.get("mint") not in _priority_mints])[:150]

    def _fetch_price_batch(chunk):
        try:
            resp = cg_client._get(
                "/simple/token_price/solana",
                {"contract_addresses": ",".join(chunk), "vs_currencies": "usd"},
                timeout=6, retries=1,
            )
        except ApiError:
            return {}  # keep partial prices from batches that succeeded
        if not isinstance(resp, dict):
            return {}
        return {str(m).lower(): _to_float(v.get("usd"))
                for m, v in resp.items() if isinstance(v, dict)}

    _chunks = [_mints[_i:_i + 50] for _i in range(0, len(_mints), 50)]
    if _chunks:
        from concurrent.futures import ThreadPoolExecutor as _TPE2

        with _TPE2(max_workers=min(3, len(_chunks))) as _ex:
            for _batch in _ex.map(_fetch_price_batch, _chunks):
                prices.update(_batch)
    for h in holdings:
        h["price_usd"] = prices.get(str(h.get("mint") or "").lower())
        h["usd_value"] = round((h.get("ui_amount") or 0) * h["price_usd"], 2) if h.get("price_usd") else None
    _priced = sum(1 for h in holdings if h.get("price_usd"))
    ranking = ("usd_value (CoinGecko simple/token_price)"
               if holdings and _priced >= max(1, len(holdings) // 2)
               else "ui_amount (prices unavailable for most holdings)")
    holdings.sort(key=lambda h: (h.get("usd_value") is None, -(h.get("usd_value") or 0)))
    # Pin majors first for display (stable sort preserves USD rank within groups)
    _major_order = [SOL_MINT, USDC_MINT, USDT_MINT, "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"]
    holdings.sort(key=lambda h: _major_order.index(h["mint"]) if h.get("mint") in _major_order else 99)
    _ranked = [h for h in holdings if (h.get("ui_amount") or 0) > 0]
    # Majors-first guarantee: native SOL + USDC are always evaluated when
    # present, even if dust tokens outrank them by raw units/USD estimate.
    _major_mints = (SOL_MINT, USDC_MINT, USDT_MINT,
                    "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN")
    _majors = [h for h in _ranked if h.get("mint") in _major_mints]
    _majors.sort(key=lambda h: _major_mints.index(h["mint"]))
    _rest = [h for h in _ranked if h.get("mint") not in _major_mints]
    targets = (_majors + _rest)[:max(0, min(max_full, 10))]
    if targets:
        from concurrent.futures import ThreadPoolExecutor

        def _evaluate(holding):
            try:
                rep = build_report(holding["mint"], cg_client, sol_client, days=days)
                snap = rep.get("snapshot", {}) or {}
                holding["symbol"] = snap.get("symbol")
                holding["name"] = snap.get("name")
                holding["score"] = rep.get("score")
                holding["band"] = rep.get("band")
                holding["price_usd"] = snap.get("price_usd")
            except Exception as exc:  # one bad token must never kill the batch
                holding["error"] = f"{type(exc).__name__}: {exc}"[:300]
            holding["evaluated"] = True

        with ThreadPoolExecutor(max_workers=min(4, len(targets))) as executor:
            list(executor.map(_evaluate, targets))
    _holdings_total = len(holdings)
    holdings = holdings[:100]  # single display cap AFTER USD ranking (dashboard slices 100 too)
    # Resolve display names for unevaluated rows via CoinGecko's Solana
    # token list (best-effort; never invent a name).
    try:
        _by_mint = _solana_token_list()
        for h in holdings:
            entry = _by_mint.get(h.get("mint")) or {}
            if not h.get("symbol"):
                h["symbol"] = entry.get("symbol")
            if not h.get("name"):
                h["name"] = entry.get("name")
    except Exception:
        pass
    return {"address": wallet_address, "holdings": holdings,
            "evaluated_count": len(targets), "ranking": ranking,
            "holdings_total": _holdings_total, "truncated": _holdings_total > 100,
            "errors": list(getattr(sol_client, "_wallet_errors", []) or [])}


def _await_future(fut, fallback, label, deadline, note_index=None):
    """Bounded gather for one concurrent task.

    On timeout/exception returns fallback() with the failure note inserted
    at the task's notes slot (note_index) — never into data slots.
    """
    try:
        return fut.result(timeout=max(1.0, deadline - time.time()))
    except Exception as exc:
        fb = fallback()
        if isinstance(fb, dict):
            return fb
        items = list(fb)
        note = f"background check failed/timed out ({label}, {type(exc).__name__})"
        if note_index is not None and 0 <= note_index < len(items) \
                and isinstance(items[note_index], list):
            items[note_index] = [*items[note_index], note]
        return tuple(items)


def build_report(query, cg_client, sol_client, days=7):
    report = {
        "query": query,
        "days": days,
        "coin_id": None,
        "snapshot": {},
        "chart": {},
        "mint": None,
        "largest_accounts": [],
        "concentration": None,
        "concentration_source": None,
        "creator": None,
        "metadata": None,
        "gt_info": None,
        "exit_slippage": None,
        "wallet_clusters": None,
        "developer_history": None,
        "liquidity_stress": None,
        "scam_patterns": None,
        "token_timeline": [],
        "score_confidence": None,
        "data_completeness": {"sections_present": 0, "sections_total": 6, "missing": []},
        "authority_details": {},
        "pools": [],
        "pools_checked": False,
        "pools_source": None,
        "total_pool_reserve_usd": None,
        "comparables": [],
        "onchain_note": None,
        "notes": [],
        "sources": [],
    }
    gt_prov, jup_prov, gtinfo_prov, sell_prov = [], [], [], []
    _build_start = time.time()
    _cg_prov_start = len(getattr(cg_client, "provenance", []) or [])
    _sol_prov_start = len(getattr(sol_client, "provenance", []) or [])
    snapshot = {}
    mint_address = None

    def _fetch_chart_and_comparables(coin_id, snap):
        try:
            chart = cg_client.market_chart(coin_id, days=days)
            report["chart"] = chart_stats(chart.get("prices"))
            if report["chart"]:
                report["sources"].append(
                    "CoinGecko /coins/{id}/market_chart (endpoint used by this agent)"
                )
        except ApiError as exc:
            report["notes"].append(f"Market chart unavailable: {exc}")
        # Same-category comparables (best-effort; proper category-id mapping
        # via /coins/categories/list, capped attempts, short timeouts).
        categories = snap.get("categories") or []
        if categories:
            cat_map = cg_client.category_map()
            candidates = []
            for category in categories[:4]:
                mapped = cat_map.get(str(category).lower()) or slugify(category)
                if mapped and mapped not in candidates:
                    candidates.append(mapped)
            for slug in candidates[:2]:
                try:
                    rows = cg_client.category_markets(slug, per_page=5)
                    report["comparables"] = [
                        {
                            "name": r.get("name"),
                            "symbol": (r.get("symbol") or "").upper(),
                            "change_24h_pct": r.get("price_change_percentage_24h"),
                        }
                        for r in rows
                        if isinstance(r, dict) and r.get("id") != coin_id
                    ]
                    if report["comparables"]:
                        report["notes"].append(f"Comparables from CoinGecko category '{slug}'.")
                    break
                except ApiError:
                    continue

    if looks_like_mint(query):
        mint_address = query
        report["notes"].append(
            "Input looks like a Solana mint address; CoinGecko coin lookup skipped."
        )
        contracted = False
        try:
            detail = cg_client.coin_by_contract("solana", query)
            if detail.get("id") and (detail.get("market_data") or {}).get("current_price"):
                snapshot = extract_snapshot(detail)
                report["coin_id"] = detail["id"]
                report["sources"].append(f"https://www.coingecko.com/en/coins/{detail['id']}")
                report["notes"].append("Resolved mint via CoinGecko /coins/solana/contract/{address}.")
                contracted = True
        except ApiError as exc:
            report["notes"].append(
                f"CoinGecko contract lookup for this mint failed ({exc}); "
                "market snapshot may be empty — Solana RPC checks below still ran."
            )
        if contracted:
            _fetch_chart_and_comparables(detail["id"], snapshot)
        elif cg_client.api_key:
            try:
                onchain = cg_client.onchain_token("solana", query)
                attrs = ((onchain or {}).get("data") or {}).get("attributes") or {}
                if attrs:
                    snapshot = {
                        "name": attrs.get("name"),
                        "symbol": (attrs.get("symbol") or "").upper() or None,
                        "price_usd": _to_float(attrs.get("price_usd")),
                        "coingecko_id": None,
                        "categories": [],
                        "solana_mint": query,
                    }
                    report["notes"].append("Token basics came from the CoinGecko onchain endpoint.")
                else:
                    report["onchain_note"] = "Onchain endpoint returned no token attributes."
            except ApiError as exc:
                report["onchain_note"] = f"CoinGecko onchain lookup unavailable: {exc}"
        else:
            report["onchain_note"] = (
                "No CoinGecko listing found for this mint (contract lookup missed); "
                "set COINGECKO_API_KEY (free Demo or Analyst key) to enable the "
                "CoinGecko onchain token lookup for raw mint addresses."
            )
    else:
        coin_id, detail = resolve_coin(cg_client, query)
        report["coin_id"] = coin_id
        snapshot = extract_snapshot(detail)
        mint_address = snapshot.get("solana_mint")
        report["sources"].append(f"https://www.coingecko.com/en/coins/{coin_id}")
        _fetch_chart_and_comparables(coin_id, snapshot)

    report["snapshot"] = snapshot

    if mint_address:
        try:
            report["mint"] = sol_client.mint_info(mint_address)
            report["sources"].append(
                f"https://explorer.solana.com/address/{mint_address}"
            )
        except ApiError as exc:
            report["mint"] = {"exists": False, "note": f"Solana RPC lookup failed: {exc}"}
            report["notes"].append(report["mint"]["note"])
    elif snapshot:
        report["notes"].append(
            "No Solana mint found in CoinGecko platform data (native/other-chain asset); "
            "Solana mint checks skipped."
        )

    # Backfill name/symbol for mint-only reports from Token-2022 metadata.
    if mint_address and not snapshot.get("name"):
        for _ext in ((report.get("mint") or {}).get("extensions") or []):
            if _ext.get("name") == "tokenMetadata":
                _state = _ext.get("state") or {}
                if _state.get("name"):
                    snapshot["name"] = _state["name"]
                if _state.get("symbol"):
                    snapshot["symbol"] = str(_state["symbol"]).upper()
                break

    # Deep checks + pools run CONCURRENTLY (independent RPC/API calls):
    # one slow upstream must never serially stall the whole report.
    # All best-effort, honestly labelled on failure; never fabricated.
    if mint_address:
        from concurrent.futures import ThreadPoolExecutor

        supply_ui = (report["mint"] or {}).get("ui_supply")
        supply_raw = (report["mint"] or {}).get("supply_raw")
        mint_block = report["mint"] or {}

        def _with_clusters(enriched, conc, source, notes):
            """Wallet-cluster + bundler analysis over wallet-classified holders."""
            clusters = None
            try:
                from concurrent.futures import ThreadPoolExecutor as _TPE

                wallet_accts = [a for a in (enriched or [])
                                if a.get("classification") == "wallet" and a.get("owner")][:6]
                if wallet_accts:
                    def _funder_for(acct):
                        owner = acct["owner"]
                        try:
                            sigs, reached = sol_client.signatures_paged(owner, max_pages=1, limit=100)
                            if not reached or not sigs:
                                return owner, None, None
                            tx = sol_client.rpc(
                                "getTransaction",
                                [sigs[-1]["signature"],
                                 {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
                            ).get("result") or {}
                            found = _parse_funding_source(tx, owner)
                            return (owner,
                                    found.get("funding_source") if found else None,
                                    found.get("funding_at") if found else None)
                        except Exception:
                            return owner, None, None

                    def _acquired_for(acct):
                        try:
                            sigs, reached = sol_client.signatures_paged(
                                acct["address"], max_pages=1, limit=100)
                            if reached and sigs:
                                return (acct["owner"], acct.get("ui_amount") or 0,
                                        sigs[-1].get("blockTime"))
                        except Exception:
                            pass
                        return (acct["owner"], acct.get("ui_amount") or 0, None)

                    with _TPE(max_workers=5) as _ex:
                        _funder_results = list(_ex.map(_funder_for, wallet_accts))
                        acquired = [r for r in _ex.map(_acquired_for, wallet_accts) if r[2] is not None]
                    funder_map = {o: s for o, s, _at in _funder_results}
                    funding_at_map = {o: at for o, _s, at in _funder_results}
                    for a in wallet_accts:
                        a["funding_source"] = funder_map.get(a["owner"])
                        a["funding_at"] = funding_at_map.get(a["owner"])
                    clusters = cluster_by_funder(wallet_accts, supply_ui, token_created_ts=None)
                    _bundled = bundled_share(acquired, supply_ui)
                    if _bundled:
                        clusters["bundled"] = _bundled
            except Exception:
                clusters = None
            return enriched[:10], conc, source, notes, clusters

        def _task_concentration():
            notes = []
            if cg_client.api_key:
                try:
                    th_accounts, th_conc = parse_top_holders(
                        cg_client.onchain_top_holders("solana", mint_address),
                        supply_raw=supply_raw, supply_ui=supply_ui,
                    )
                    if th_conc:
                        enriched, wallet_stats = sol_client.classify_holder_addresses(th_accounts, supply_ui)
                        if wallet_stats:
                            th_conc.update(wallet_stats)
                        return _with_clusters(
                            enriched, th_conc,
                            "CoinGecko Onchain top_holders API + owner classification", notes)
                except ApiError as exc:
                    notes.append(f"CoinGecko top_holders unavailable ({exc}); falling back to Solana RPC.")
            try:
                largest_all = sol_client.largest_accounts(mint_address)
                if largest_all:
                    enriched, wallet_stats = sol_client.classify_largest(largest_all, supply_ui)
                    conc = concentration_stats(enriched, supply_ui) or {}
                    source = "Solana RPC getTokenLargestAccounts (token accounts incl. vaults)"
                    if wallet_stats:
                        conc.update(wallet_stats)
                        source += " + owner-program classification (wallet vs vault/staked)"
                    return _with_clusters(enriched, (conc or None), source, notes)
            except ApiError as exc:
                notes.append(f"Largest-accounts lookup unavailable: {exc}")
            return [], None, None, notes, None

        def _task_creator():
            try:
                return sol_client.deployer_info(mint_address), []
            except (ApiError, ValueError, KeyError, TypeError) as exc:
                return None, [f"Creator trace unavailable: {exc}"]

        def _task_metadata():
            try:
                return sol_client.metadata_info(mint_address), []
            except (ApiError, ValueError) as exc:
                return None, [f"Metadata PDA lookup unavailable: {exc}"]

        def _task_authority_details():
            details = {}
            for label, addr in (("mint", mint_block.get("mint_authority")),
                                ("freeze", mint_block.get("freeze_authority"))):
                try:
                    detail = sol_client.authority_detail(addr) if addr else None
                except Exception:
                    detail = None  # one bad address must never kill the report
                if detail:
                    details[label] = detail
            return (details,)

        def _task_pools():
            notes = []
            pools = []
            source = None
            checked = False  # True only when a source actually responded
            gt_prov = []
            if cg_client.api_key:
                try:
                    pools = parse_pools(cg_client.onchain_pools("solana", mint_address), mint_address)
                    checked = True
                    if pools:
                        source = "CoinGecko Onchain API (/onchain/networks/solana/tokens/{address}/pools)"
                except ApiError as exc:
                    notes.append(f"CoinGecko onchain pools unavailable ({exc}); using fallback.")
            if not pools:
                gt_client = GeckoTerminalClient()
                try:
                    pools = gt_client.top_pools(mint_address, limit=10)
                    checked = True
                    if pools:
                        source = "GeckoTerminal public API (CoinGecko) — no CoinGecko key used for pools"
                except ApiError as exc:
                    notes.append(f"Pool data unavailable from both sources: {exc}")
                gt_prov = gt_client.provenance
            return pools, source, notes, checked, gt_prov

        def _task_gt_info():
            notes = []
            if cg_client.api_key:
                try:
                    return parse_gt_info(cg_client.onchain_token_info("solana", mint_address)), [], []
                except ApiError as exc:
                    notes.append(f"CoinGecko token info unavailable ({exc}); trying GeckoTerminal public API.")
            gt_client = GeckoTerminalClient()
            try:
                return gt_client.token_info(mint_address), notes, gt_client.provenance
            except ApiError as exc:
                return None, notes + [f"GeckoTerminal token info unavailable: {exc}"], gt_client.provenance

        def _task_exit_slippage():
            snap_now = report.get("snapshot") or {}
            price = snap_now.get("price_usd")
            decimals = mint_block.get("decimals")
            if not price or decimals is None:
                return None, [], []
            jup_client = JupiterClient()
            try:
                amount_raw = int((1000.0 / float(price)) * (10 ** int(decimals)))
                if amount_raw < 1:
                    return None, [], jup_client.provenance
                quote = jup_client.quote(mint_address, SOL_MINT, amount_raw)
                gap_pct = None
                try:
                    sp = cg_client._get("/simple/price", {"ids": "solana", "vs_currencies": "usd"},
                                        timeout=8, retries=0)
                    sol_price = float(sp["solana"]["usd"])
                    out_amount = _to_float(quote.get("out_amount"))
                    if sol_price and out_amount:
                        expected = 1000.0 / sol_price * 1e9
                        gap_pct = round((expected - out_amount) / expected * 100, 3)
                except (ApiError, KeyError, TypeError, ValueError):
                    pass
                return {"status": "ok", "amount_usd": 1000, "gap_pct": gap_pct, **quote}, [], jup_client.provenance
            except ApiError as exc:
                msg = str(exc)
                # Network-blocked Jupiter (tunnel/429/timeout) is noise on
                # every report — suppress the note, keep provenance only.
                if any(k in msg for k in ("429", "tunnel", "Tunnel", "network", "timed out", "Timeout")):
                    return None, [], jup_client.provenance
                return None, [f"Jupiter exit quote unavailable: {exc}"], jup_client.provenance

        _deadline = time.time() + 25

        def _await(fut, fallback, label, note_index=None):
            return _await_future(fut, fallback, label, _deadline, note_index)

        executor = ThreadPoolExecutor(max_workers=7)
        try:
            fut_conc = executor.submit(_task_concentration)
            fut_creator = executor.submit(_task_creator)
            fut_metadata = executor.submit(_task_metadata)
            fut_auth = executor.submit(_task_authority_details)
            fut_pools = executor.submit(_task_pools)
            fut_gt = executor.submit(_task_gt_info)
            fut_exit = executor.submit(_task_exit_slippage)
            largest_accounts, concentration, conc_source, conc_notes, wallet_clusters = _await(
                fut_conc, lambda: ([], None, None, [], None), "concentration", note_index=3)
            report["largest_accounts"] = largest_accounts
            report["concentration"] = concentration
            report["concentration_source"] = conc_source
            report["notes"].extend(conc_notes)
            creator, creator_notes = _await(fut_creator, lambda: (None, []), "creator")
            report["creator"] = creator
            report["notes"].extend(creator_notes)
            report["wallet_clusters"] = wallet_clusters
            if wallet_clusters and creator:
                _funders = {c.get("funder") for c in (wallet_clusters.get("clusters") or [])}
                wallet_clusters["linked_to_deployer"] = sorted(
                    f for f in _funders
                    if f in (creator.get("deployer"), creator.get("funding_source")) and f)
                _cts = creator.get("creation_block_time")
                if _cts:
                    _kept, _infra, _insider = [], [], 0.0
                    for _cl in wallet_clusters.get("clusters") or []:
                        if _cl.get("_earliest_funding_at") and _cl["_earliest_funding_at"] < _cts - 30 * 86400:
                            _infra.append(_cl)
                        else:
                            _kept.append(_cl)
                            _insider += _cl.get("share_pct") or 0
                    if _infra:
                        wallet_clusters["clusters"] = _kept
                        wallet_clusters["infra_clusters"] = (
                            wallet_clusters.get("infra_clusters") or []) + _infra
                        wallet_clusters["insider_share_pct"] = round(_insider, 2)
                    # Funder-age rule: funders whose own history predates the
                    # token by >30d are exchange/infra wallets, not insiders.
                    _still_kept = []
                    for _cl in wallet_clusters.get("clusters") or []:
                        _funder_first = None
                        try:
                            _fsigs, _freached = sol_client.signatures_paged(
                                _cl.get("funder"), max_pages=1, limit=100)
                            if _freached and _fsigs:
                                _funder_first = _fsigs[-1].get("blockTime")
                        except Exception:
                            _funder_first = None
                        if _funder_first and _funder_first < _cts - 30 * 86400:
                            wallet_clusters.setdefault("infra_clusters", []).append(_cl)
                        else:
                            _still_kept.append(_cl)
                    if len(_still_kept) != len(wallet_clusters.get("clusters") or []):
                        wallet_clusters["clusters"] = _still_kept
                        wallet_clusters["insider_share_pct"] = round(
                            sum(c.get("share_pct") or 0 for c in _still_kept), 2)
            if wallet_clusters:
                for _cl in (wallet_clusters.get("clusters") or []) + (wallet_clusters.get("infra_clusters") or []):
                    _cl.pop("_earliest_funding_at", None)
            metadata, metadata_notes = _await(fut_metadata, lambda: (None, []), "metadata")
            report["metadata"] = metadata
            report["notes"].extend(metadata_notes)
            report["authority_details"] = _await(fut_auth, lambda: ({},), "authority")[0]
            pools, pools_source, pools_notes, pools_checked, gt_prov = _await(
                fut_pools, lambda: ([], None, [], False, []), "pools", note_index=2)
            report["notes"].extend(pools_notes)
            report["pools_checked"] = pools_checked
            if pools:
                report["pools"] = pools[:10]
                report["pools_source"] = pools_source
                report["total_pool_reserve_usd"] = sum(p["reserve_usd"] or 0 for p in report["pools"])
                report["sources"].append(f"Top pools via {pools_source}")
            gt_info, gt_notes, gtinfo_prov = _await(fut_gt, lambda: (None, [], []), "gt_info")
            report["gt_info"] = gt_info
            report["notes"].extend(gt_notes)
            exit_slippage, exit_notes, jup_prov = _await(
                fut_exit, lambda: (None, [], []), "exit_slippage", note_index=1)
            report["exit_slippage"] = exit_slippage
            report["notes"].extend(exit_notes)
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    # Sell-route simulation (post-gather, best-effort, skipped if out of budget).
    if time.time() - _build_start < 20:
        try:
            _sell = _sell_simulation(report, sol_client, deadline_ts=_build_start + 40)
        except Exception as exc:
            _sell = {"status": "unavailable", "note": f"{type(exc).__name__}: {exc}"}
    else:
        _sell = {"status": "unavailable", "note": "skipped: report deadline budget reached"}
    _sell_prov = _sell.pop("_provenance", []) if isinstance(_sell, dict) else []
    report["sell_simulation"] = _sell
    sell_prov = _sell_prov

    # Developer history (needs creator from gather; bounded by deadline budget).
    report["developer_history"] = None
    if (report.get("creator") or {}).get("known") and time.time() - _build_start < 20:
        try:
            report["developer_history"] = _developer_history(
                report, cg_client, sol_client, deadline_ts=_build_start + 40)
        except Exception:
            report["developer_history"] = None

    flags = risk_flags(
        snapshot,
        report["mint"],
        report["chart"],
        pools=report["pools"],
        total_pool_reserve_usd=report["total_pool_reserve_usd"],
        concentration=report.get("concentration"),
        creator=report.get("creator"),
        metadata=report.get("metadata"),
        now_ts=time.time(),
        exit_slippage=report.get("exit_slippage"),
        gt_info=report.get("gt_info"),
        authority_details=report.get("authority_details"),
        pools_checked=report.get("pools_checked", False),
        sell_simulation=report.get("sell_simulation"),
        wallet_clusters=report.get("wallet_clusters"),
        developer_history=report.get("developer_history"),
    )
    score, band = risk_score(flags)
    report["flags"] = flags
    report["score"] = score
    report["band"] = band
    _sections = {
        "market snapshot": bool((report.get("snapshot") or {}).get("price_usd")),
        "price chart": bool((report.get("chart") or {}).get("points")),
        "mint checks": bool(report.get("mint") and report["mint"].get("exists")),
        "pools": bool(report.get("pools")),
        "holders": bool(report.get("concentration")),
        "metadata": bool(report.get("metadata") and report["metadata"].get("exists")),
    }
    report["data_completeness"] = {
        "sections_present": sum(1 for v in _sections.values() if v),
        "sections_total": len(_sections),
        "missing": [k for k, v in _sections.items() if not v],
    }
    _present = report["data_completeness"]["sections_present"]
    report["score_confidence"] = "High" if _present >= 5 else ("Medium" if _present >= 3 else "Low")
    report["liquidity_stress"] = liquidity_stress(report)
    report["scam_patterns"] = scam_patterns(report)
    report["token_timeline"] = token_timeline(report)
    report["provenance"] = (
        list(getattr(cg_client, "provenance", []) or [])[_cg_prov_start:]
        + list(getattr(sol_client, "provenance", []) or [])[_sol_prov_start:]
        + list(gt_prov or []) + list(jup_prov or []) + list(gtinfo_prov or []) + list(sell_prov or [])
    )[-100:]  # per-report slice: never ship the server's whole history
    _stale = getattr(cg_client, "_stale_hits", []) or []
    if _stale:
        report["notes"].append(
            f"Stale cached CoinGecko data served for: {', '.join(sorted(set(_stale)))} "
            "(live fetch failed; values may be up to ~24h old — see provenance timestamps)."
        )
    report["narrative"] = build_narrative(report)
    return report


def build_narrative(report):
    """Grounded summary: sentences built only from numbers in the report.

    Deliberately asserts no causality ("why") that the data cannot support;
    relative-to-category and liquidity statements are computed, not invented.
    """
    snap = report.get("snapshot", {}) or {}
    chart = report.get("chart", {}) or {}
    mint = report.get("mint") or {}
    sentences = []
    name = snap.get("name") or report.get("query", "this token")
    change24 = snap.get("change_24h_pct")
    comps = [c.get("change_24h_pct") for c in report.get("comparables", []) if c.get("change_24h_pct") is not None]
    if change24 is not None and comps:
        avg = sum(comps) / len(comps)
        rel = change24 - avg
        direction = "outperforming" if rel > 0 else "underperforming" if rel < 0 else "tracking"
        sentences.append(
            f"{name} is {direction} its CoinGecko category average over 24h "
            f"({change24:+.2f}% vs {avg:+.2f}% average across {len(comps)} comparables)."
        )
    elif change24 is not None:
        sentences.append(f"{name} moved {change24:+.2f}% in the last 24 hours (CoinGecko).")

    if chart.get("change_pct") is not None and chart.get("range_pct") is not None:
        sentences.append(
            f"Over the {report.get('days', 7)}-day chart window it changed {chart['change_pct']:+.2f}% "
            f"with an intra-window range of {chart['range_pct']:.1f}% of the starting price."
        )

    total_reserve = report.get("total_pool_reserve_usd")
    if total_reserve is not None:
        pools = report.get("pools") or []
        sentences.append(
            f"Across its top {len(pools)} DEX pools, ${total_reserve:,.0f} of reserves are tracked "
            f"({report.get('pools_source') or 'pool source n/a'})."
        )

    if total_reserve:
        sentences.append(
            f"Tracked pool liquidity totals ${total_reserve:,.0f} — a $500 order is "
            f"~{500 / total_reserve * 100:.1f}% of it before fees/slippage."
        )
    if mint.get("exists"):
        freeze = mint.get("freeze_authority")
        mint_auth = mint.get("mint_authority")
        if freeze:
            sentences.append(
                f"IMPORTANT: the Solana mint still has an active freeze authority ({freeze}), "
                "meaning holder accounts can be frozen by that key."
            )
        elif mint_auth:
            sentences.append(
                f"The Solana mint still has an active mint authority ({mint_auth}), "
                "so new supply can still be created."
            )
        elif mint.get("authorities_unknown"):
            sentences.append(
                "On Solana, mint authorities could not be verified from this RPC response "
                "(supply was readable, authority fields were not) — treated as unknown, not revoked."
            )
        else:
            sentences.append(
                "On Solana, neither mint nor freeze authority is set on this mint — "
                "supply and balances cannot be expanded or frozen by an authority key."
            )

    price, ath = snap.get("price_usd"), snap.get("ath_usd")
    if price and ath and ath > 0:
        drawdown = (ath - price) / ath * 100
        sentences.append(f"The price sits {drawdown:.0f}% below its all-time high of {_fmt_usd(ath)}.")

    creator = report.get("creator") or {}
    if creator.get("known") and creator.get("creation_block_time"):
        from datetime import datetime, timezone

        created_date = datetime.fromtimestamp(creator["creation_block_time"], tz=timezone.utc).date().isoformat()
        sentences.append(
            f"The mint was created on {created_date} by wallet {creator.get('deployer')} "
            f"({creator.get('deployer_tx_count_observed')} observed transactions"
            f"{' (capped page)' if creator.get('capped') else ''})."
        )
    concentration = report.get("concentration") or {}
    if concentration.get("top10_pct") is not None:
        sentences.append(
            f"The top 10 token accounts hold {concentration['top10_pct']:.1f}% of supply "
            "(accounts include pool vaults/CEX/vesting wallets, so this is an upper bound, not a holder count)."
        )
    metadata = report.get("metadata") or {}
    if metadata.get("exists") and metadata.get("is_mutable"):
        sentences.append(
            f"Token metadata is mutable by update authority {metadata.get('update_authority')} — "
            "name, symbol and URI can be changed after launch."
        )
    pool_dates = sorted(str(p.get("created_at")) for p in (report.get("pools") or []) if p.get("created_at"))
    if pool_dates:
        sentences.append(f"The oldest of its top pools dates to {pool_dates[0][:10]}.")
    sentences.append(
        "No cause for any move is asserted here — these figures describe what the "
        "data shows, with sources listed below."
    )
    return sentences


def build_compare(queries, cg_client, sol_client, days=7):
    """Build one report per query (compare mode, parallel). Failures = error rows."""
    queries = list(queries)[:10]  # hard cap: never storm upstreams from one call
    from concurrent.futures import ThreadPoolExecutor

    def _one(q):
        # Fresh clients per query: per-report provenance stays uncontaminated
        # (shared disk cache still dedupes upstream calls).
        _cg = CoingeckoClient(api_key=cg_client.api_key, tier=getattr(cg_client, "tier", None),
                              base_url=cg_client.base_url, cache_dir=cg_client.cache_dir,
                              cache_ttl=cg_client.cache_ttl)
        _sol = SolanaClient(rpc_url=sol_client.rpc_url)
        try:
            return build_report(q, _cg, _sol, days=days)
        except Exception as exc:
            return {"query": q, "error": f"{type(exc).__name__}: {exc}"[:300],
                    "snapshot": {}, "flags": [],
                    "score": None, "band": "n/a", "mint": None, "chart": {}}

    with ThreadPoolExecutor(max_workers=min(4, max(1, len(queries)))) as executor:
        return list(executor.map(_one, queries))


def evaluate_alerts(prev, curr, *, price_move_pct=10.0, band_worsened=True):
    """Pure monitor logic: compare two consecutive reports, return alert strings."""
    alerts = []
    if prev is None or curr is None or curr.get("error"):
        return alerts
    p_price = (((prev.get("snapshot") or {}).get("price_usd")) or 0)
    c_price = (((curr.get("snapshot") or {}).get("price_usd")) or 0)
    if p_price and c_price:
        move = (c_price - p_price) / p_price * 100
        if abs(move) >= price_move_pct:
            alerts.append(f"PRICE {move:+.2f}% since last check (${p_price:,.6f} -> ${c_price:,.6f})")
    order = {"Low": 0, "Medium": 1, "High": 2}
    if band_worsened and order.get(curr.get("band"), 0) > order.get(prev.get("band"), 0):
        alerts.append(f"RISK BAND WORSENED {prev.get('band')} -> {curr.get('band')} (score {curr.get('score')})")
    prev_mint, curr_mint = prev.get("mint") or {}, curr.get("mint") or {}
    if prev_mint.get("exists") and curr_mint.get("exists") and not prev_mint.get("freeze_authority") \
            and not prev_mint.get("authorities_unknown") and curr_mint.get("freeze_authority"):
        alerts.append("CRITICAL: freeze authority APPEARED on the mint since last check")
    if prev_mint.get("exists") and curr_mint.get("exists") and not prev_mint.get("mint_authority") \
            and not prev_mint.get("authorities_unknown") and curr_mint.get("mint_authority"):
        alerts.append("CRITICAL: mint authority APPEARED on the mint since last check")
    prev_reserve, curr_reserve = prev.get("total_pool_reserve_usd"), curr.get("total_pool_reserve_usd")
    if prev_reserve:
        curr_disp = curr_reserve if curr_reserve is not None else 0
        drop = (prev_reserve - curr_disp) / prev_reserve * 100
        if drop >= 25:
            alerts.append(f"LIQUIDITY -{drop:.1f}% across top pools (${prev_reserve:,.0f} -> ${curr_disp:,.0f})")
    return alerts


def render_compare_markdown(reports):
    lines = [
        "# Token comparison (CoinGecko + Solana mint checks)",
        "",
        "| Token | Price (USD) | Market cap | 24h | Risk score | Freeze auth | Mint auth | Top flag |",
        "|---|---:|---:|---:|---:|---|---|---|",
    ]
    for rep in reports:
        if rep.get("error"):
            lines.append(f"| {rep['query']} | ERROR | | | | | | {rep['error']} |")
            continue
        snap = rep.get("snapshot", {}) or {}
        mint = rep.get("mint") or {}
        top_flags = [f for f in rep.get("flags", []) if f["level"] in ("high", "medium")]
        top = top_flags[0]["title"] if top_flags else "none"
        token = snap.get("name") or rep["query"]
        if snap.get("symbol"):
            token = f"{token} ({snap['symbol']})"
        lines.append(
            f"| {token} | {_fmt_usd(snap.get('price_usd'))} | {_fmt_usd(snap.get('market_cap_usd'), 0)} "
            f"| {_fmt_pct(snap.get('change_24h_pct'))} | {rep.get('score')}/100 {rep.get('band')} "
            f"| {'ACTIVE' if mint.get('freeze_authority') else 'none'} "
            f"| {'ACTIVE' if mint.get('mint_authority') else 'none'} | {top} |"
        )
    lines += [
        "",
        "Market data via CoinGecko API: https://www.coingecko.com/en/api",
        "Research tool only — not financial advice.",
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def _fmt_val(v):
    """Compact repr-safe formatting for raw upstream state values."""
    if v is None:
        return "none"
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (list, dict)):
        return f"[{len(v)} items]" if v else "none"
    s = str(v)
    return s if len(s) <= 44 else s[:41] + "…"


def _fmt_usd(value, digits=2):
    if value is None:
        return "n/a"
    if abs(value) < 0.01:
        return "$" + f"{value:,.10f}".rstrip("0").rstrip(".")
    if abs(value) < 1:
        return f"${value:,.6f}"
    return f"${value:,.{digits}f}"


def _fmt_pct(value):
    return "n/a" if value is None else f"{value:+.2f}%"


def render_markdown(report):
    snap = report.get("snapshot", {}) or {}
    mint = report.get("mint") or {}
    chart = report.get("chart", {}) or {}
    name = snap.get("name") or report["query"]
    symbol = snap.get("symbol") or ""
    title = name if not symbol else f"{name} ({symbol})"
    lines = [
        f"# Token due-diligence memo — {title}",
        "",
        f"Query: `{report['query']}`  |  Window: last {report.get('days', 7)} day(s)  |  "
        f"Generated by long-tail-token-diligence-agent",
        "",
        "## Snapshot (CoinGecko API)",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Price (USD) | {_fmt_usd(snap.get('price_usd'))} |",
        f"| Market cap (USD) | {_fmt_usd(snap.get('market_cap_usd'), 0)} |",
        f"| Market-cap rank | {snap.get('rank') or 'n/a'} |",
        f"| 24h change | {_fmt_pct(snap.get('change_24h_pct'))} |",
        f"| 7d change (CoinGecko) | {_fmt_pct(snap.get('change_7d_pct'))} |",
        f"| 24h volume (USD) | {_fmt_usd(snap.get('volume_24h_usd'), 0)} |",
        f"| All-time high | {_fmt_usd(snap.get('ath_usd'))} ({snap.get('ath_date') or 'n/a'}) |",
        f"| CoinGecko id | {snap.get('coingecko_id') or report.get('coin_id') or 'n/a'} |",
        f"| Solana mint | {snap.get('solana_mint') or (report['query'] if looks_like_mint(report['query']) else '') or 'n/a'} |",
        f"| FDV (USD) | {_fmt_usd(snap.get('fdv_usd'), 0)} |",
        f"| Homepage | {snap.get('homepage') or 'n/a'} |",
        f"| Twitter | {('@' + snap['twitter']) if snap.get('twitter') else 'n/a'} |",
        f"| GitHub | {snap.get('github') or 'n/a'} |",
        f"| Dev commits (4w) | {snap.get('dev_commits_last_4_weeks') if snap.get('dev_commits_last_4_weeks') is not None else 'n/a'} |",
        "",
    ]
    if chart:
        lines += [
            f"## Chart window ({report.get('days', 7)}d, CoinGecko market_chart)",
            "",
            f"- Start {_fmt_usd(chart.get('first_usd'))} -> end {_fmt_usd(chart.get('last_usd'))} "
            f"({_fmt_pct(chart.get('change_pct'))})",
            f"- High {_fmt_usd(chart.get('high_usd'))} / Low {_fmt_usd(chart.get('low_usd'))} "
            f"(range {chart.get('range_pct'):.1f}% of start)" if chart.get("range_pct") is not None else "- High/low n/a",
        ]
        if chart.get("daily_return_stdev_pct") is not None:
            lines.append(f"- Step-return stdev: {chart['daily_return_stdev_pct']:.2f}%")
        lines.append("")

    if report.get("narrative"):
        lines += ["## What's happening (grounded summary)", ""]
        for sentence in report["narrative"]:
            lines.append(f"- {sentence}")
        lines.append("")

    if report.get("pools"):
        lines += [
            f"## Top DEX pools ({report.get('pools_source') or 'source n/a'})",
            "",
            "| Pool | DEX | Reserve (USD) | 24h volume (USD) | Token price in pool |",
            "|---|---|---:|---:|---:|",
        ]
        for pool in report["pools"]:
            lines.append(
                f"| {pool.get('name') or 'n/a'} | {pool.get('dex') or 'n/a'} "
                f"| {_fmt_usd(pool.get('reserve_usd'), 0)} | {_fmt_usd(pool.get('volume24h_usd'), 0)} "
                f"| {_fmt_usd(pool.get('price_usd')) if pool.get('is_base') else '—'} |"
            )
        if report.get("total_pool_reserve_usd") is not None:
            lines.append(f"\nTotal reserves across pools shown: **${report['total_pool_reserve_usd']:,.0f}**")
        lines.append("")

    # --- Deep checks (Token-2022, concentration, creator, metadata) ---
    mint_block = report.get("mint") or {}
    exts = mint_block.get("extensions") or []
    concentration = report.get("concentration") or {}
    creator = report.get("creator") or {}
    metadata = report.get("metadata") or {}
    if exts or concentration or creator or metadata or report.get("authority_details"):
        lines += ["## Deep checks", ""]
        if mint_block.get("token_program"):
            friendly_program = {
                "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA": "SPL Token (classic)",
                "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb": "Token-2022",
            }.get(mint_block["token_program"], mint_block["token_program"])
            lines.append(f"- Token program: `{friendly_program}`")
        if exts:
            lines.append("- Token-2022 extensions:")
            for ext in exts:
                state = ext.get("state") or {}
                detail = ", ".join(
                    f"{k}={_fmt_val(v)}" for k, v in list(state.items())
                    if v not in (None, [], {})
                ) or "enabled"
                lines.append(f"  - **{ext.get('name')}**: {detail}")
        else:
            lines.append("- Token-2022 extensions: none (classic SPL mint)")
        if concentration:
            source_note = f" (via {report['concentration_source']})" if report.get("concentration_source") else ""
            lines.append(
                f"- Token-account concentration: top1 {concentration.get('top1_pct')}% · "
                f"top5 {concentration.get('top5_pct')}% · top10 {concentration.get('top10_pct')}% · "
                f"top20 {concentration.get('top20_pct')}% of supply{source_note}"
            )
            lines.append("  (Token *accounts*, incl. pool vaults/CEX/vesting wallets — not unique holders.)")
            supply_ui = mint_block.get("ui_supply") or 0
            for rank, acct in enumerate(report.get("largest_accounts") or [], 1):
                share = (acct.get("ui_amount") or 0) / supply_ui * 100 if supply_ui else 0
                class_note = f" [{acct['classification']}]" if acct.get("classification") else ""
                lines.append(f"  - #{rank} `{acct.get('address')}` — {acct.get('ui_amount'):,.0f} ({share:.2f}%){class_note}"
                             if isinstance(acct.get("ui_amount"), (int, float)) else f"  - #{rank} `{acct.get('address')}`{class_note}")
        if creator:
            if creator.get("known"):
                lines.append(
                    f"- Creator fingerprint: minted by `{creator.get('deployer')}` "
                    f"(creation tx {creator.get('creation_signature') or 'n/a'}), "
                    f"{creator.get('deployer_tx_count_observed')} signer txs observed"
                    f"{' (capped page)' if creator.get('capped') else ''}"
                    + (f", funded by `{creator['funding_source']}`" if creator.get("funding_source") else "")
                )
            else:
                lines.append(f"- Creator fingerprint: unknown — {creator.get('note') or 'creation tx not traceable within RPC caps'}")
        if metadata:
            if metadata.get("exists"):
                lines.append(
                    f"- Metaplex metadata (PDA `{metadata.get('pda')}`): name={metadata.get('name')!r} "
                    f"symbol={metadata.get('symbol')!r} mutable={str(metadata.get('is_mutable')).lower()} "
                    f"update_authority=`{metadata.get('update_authority')}`"
                )
            else:
                lines.append("- Metaplex metadata: no metadata PDA found for this mint")
        gt_info = report.get("gt_info") or {}
        if gt_info:
            _gt_parts = []
            if gt_info.get("gt_score") is not None:
                _gt_parts.append(f"gt_score={gt_info.get('gt_score')}")
            if gt_info.get("is_honeypot") is not None:
                _gt_parts.append(f"honeypot={str(gt_info.get('is_honeypot')).lower()}")
            if gt_info.get("developer_holding_percentage") is not None:
                _gt_parts.append(f"developer_holding={gt_info.get('developer_holding_percentage')}%")
            if gt_info.get("holders") is not None:
                _gt_parts.append(f"holders={gt_info.get('holders')}")
            if _gt_parts:
                lines.append(
                    f"- GeckoTerminal intel ({gt_info.get('source') or 'CoinGecko onchain info'}): "
                    + " ".join(_gt_parts)
                )
        exit_info = report.get("exit_slippage") or {}
        if exit_info.get("status") == "ok":
            lines.append(
                f"- Jupiter exit check (${exit_info.get('amount_usd')} sell): price impact "
                f"{exit_info.get('price_impact_pct')}% · below-spot gap {exit_info.get('gap_pct')}% · "
                f"route steps {exit_info.get('route_steps')}"
            )
        sell_info = report.get("sell_simulation") or {}
        if sell_info.get("status") == "ok":
            lines.append(
                f"- Sell simulation (Jupiter): {'succeeded' if sell_info.get('ok') else 'REVERTED (' + str(sell_info.get('err')) + ')'} "
                f"for a ${sell_info.get('amount_usd_target', 1000):,.0f} sell from largest holder `{sell_info.get('holder')}`"
            )
        elif sell_info.get("note"):
            lines.append(f"- Sell simulation: unavailable ({sell_info.get('note')})")
        _clusters = report.get("wallet_clusters") or {}
        if _clusters.get("insider_share_pct") is not None:
            lines.append(
                f"- Wallet clusters: possibly linked wallets (shared funding source) hold "
                f"{_clusters['insider_share_pct']}% of supply across {len(_clusters.get('clusters') or [])} cluster(s)"
                + (f"; linked to deployer funding: {', '.join(_clusters.get('linked_to_deployer') or [])}"
                   if _clusters.get("linked_to_deployer") else "")
                + " — correlation, not proof of one operator"
            )
        _bundled = _clusters.get("bundled") or {}
        if _bundled.get("share_pct"):
            lines.append(
                f"- Bundler-like acquisition: {_bundled['share_pct']}% of supply acquired within "
                f"a {_bundled.get('window_seconds', 120)}s launch window "
                f"(token-account creation used as acquisition-time proxy)"
            )
        _devhist = report.get("developer_history") or {}
        if _devhist:
            lines.append(
                f"- Developer history: {_devhist.get('evaluated_count')} prior token(s) evaluated, "
                f"{_devhist.get('abandoned_count')} abandoned, behavior score {_devhist.get('behavior_score')}/100"
            )
        _stress = report.get("liquidity_stress") or {}
        if _stress.get("scenarios"):
            lines.append(
                "- Liquidity stress: "
                + "; ".join(f"{s['sellers']} sell ${s['sell_usd']:,.0f} ≈ {s['est_impact_pct']}% impact"
                            for s in _stress["scenarios"])
                + f" (absorbs ~${_stress.get('absorb_10pct_usd'):,.0f} before ~10% impact — estimate)"
            )
        _pats = report.get("scam_patterns") or {}
        if _pats:
            _matched = [p["name"] for p in _pats.get("patterns", []) if p.get("matched")]
            lines.append(
                f"- Scam-pattern matches: {_pats.get('matched_count')}/{_pats.get('total')} "
                f"({'; '.join(_matched) or 'none'})"
            )
        for label, detail in (report.get("authority_details") or {}).items():
            lines.append(f"- {label} authority is an SPL multisig: {detail.get('m')}-of-{detail.get('n')} signers required")
        lines.append("")

    _timeline = report.get("token_timeline") or []
    if _timeline:
        lines += ["## Timeline", ""]
        for _ev in _timeline:
            lines.append(f"- **{_ev.get('when')}** — {_ev.get('label')}: {_ev.get('detail')}")
        lines.append("")

    lines += ["## Solana mint checks (JSON-RPC getAccountInfo, jsonParsed)", ""]
    if mint.get("exists"):
        lines += [
            f"- Supply (uiAmount): {mint.get('ui_supply')}",
            f"- Decimals: {mint.get('decimals')}",
            f"- Mint authority: `{mint.get('mint_authority') or ('unknown (not read)' if mint.get('authorities_unknown') else 'none (revoked)')}`",
            f"- Freeze authority: `{mint.get('freeze_authority') or ('unknown (not read)' if mint.get('authorities_unknown') else 'none (revoked)')}`",
        ]
        if mint.get("note"):
            lines.append(f"- Note: {mint['note']}")
    elif mint:
        lines.append(f"- {mint.get('note') or 'No mint data returned.'}")
    else:
        lines.append("- Not applicable (no Solana mint resolved).")
    if report.get("onchain_note"):
        lines.append(f"- {report['onchain_note']}")
    lines.append("")

    lines += [
        "## Risk flags",
        "",
        f"**Heuristic risk score: {report.get('score')}/100 ({report.get('band')})** "
        "(high=25, medium=10, low=3, info=0; capped at 100).",
        "",
    ]
    _comp = report.get("data_completeness") or {}
    if _comp:
        lines.append(
            f"Data completeness: {_comp.get('sections_present')}/{_comp.get('sections_total')} sections present"
            + (f" (missing: {', '.join(_comp.get('missing') or [])} — score may be understated)"
               if _comp.get("missing") else " — complete")
        )
        lines.append("")
    for flag in report.get("flags", []):
        lines.append(f"- **[{flag['level']}] {flag['title']}** — {flag['detail']}")
    lines.append("")

    if report.get("comparables"):
        lines += ["## Same-category comparables (CoinGecko, 24h change)", ""]
        for row in report["comparables"]:
            lines.append(f"- {row.get('name')} ({row.get('symbol')}): {_fmt_pct(row.get('change_24h_pct'))}")
        lines.append("")

    if report.get("notes"):
        lines += ["## Agent notes", ""]
        for note in report["notes"]:
            lines.append(f"- {note}")
        lines.append("")

    lines += ["## Sources", ""]
    seen = set()
    for src in report.get("sources", []):
        if src not in seen:
            lines.append(f"- {src}")
            seen.add(src)
    lines += [
        "",
        "Market data via CoinGecko API: https://www.coingecko.com/en/api",
        "",
        "---",
        "Research tool only — not financial advice. Figures are a snapshot from the "
        "APIs above at run time; always verify independently before acting.",
        "",
    ]
    return "\n".join(lines)
