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
import json
import math
import os
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request

COINGECKO_BASE = "https://api.coingecko.com/api/v3"
DEFAULT_RPC_URL = "https://api.mainnet-beta.solana.com"
USER_AGENT = "long-tail-token-diligence-agent/1.0"


class ApiError(Exception):
    """Raised when an upstream API returns an error or non-JSON body."""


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
            raw = exc.read().decode("utf-8", "replace")
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if retryable and attempt < retries:
                wait = 1.0 * (attempt + 1)
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                if retry_after:
                    try:
                        # Cap aggressively: a 30s+ Retry-After makes the demo
                        # feel frozen; degrading one section beats stalling.
                        wait = min(float(retry_after), 5.0)
                    except ValueError:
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
            raise ApiError(f"HTTP {exc.code} from {url.split('?')[0]}: {message[:300]}") from exc
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
                last_exc = exc
                continue
            raise ApiError(f"network error calling {url.split('?')[0]}: {exc.reason}") from exc
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise ApiError(f"non-JSON response from {url.split('?')[0]}") from exc
    raise ApiError(f"request failed after retries: {last_exc}")


# --------------------------------------------------------------------------
# CoinGecko client
# --------------------------------------------------------------------------

class CoingeckoClient:
    def __init__(self, api_key=None, base_url=COINGECKO_BASE, cache_dir=None, cache_ttl=60):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key or None
        self.cache_dir = cache_dir
        self.cache_ttl = cache_ttl  # seconds; 0 disables (used by monitor mode)

    def _headers(self):
        if self.api_key:
            # Works for both Demo (x-cg-demo-api-key) and Analyst/Pro keys
            # when sent against the public base URL; harmless otherwise.
            return {"x-cg-demo-api-key": self.api_key}
        return {}

    def _cache_path(self, url):
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, digest + ".json")

    def _get(self, path, params=None, timeout=20, retries=2):
        qs = urllib.parse.urlencode(params or {})
        url = f"{self.base_url}{path}" + (f"?{qs}" if qs else "")
        if self.cache_dir and self.cache_ttl > 0:
            cache_file = self._cache_path(url)
            try:
                if os.path.isfile(cache_file) and (time.time() - os.path.getmtime(cache_file)) < self.cache_ttl:
                    with open(cache_file, encoding="utf-8") as fh:
                        return json.load(fh)
            except (OSError, ValueError):
                pass
        data = http_json(url, headers=self._headers(), timeout=timeout, retries=retries)
        if self.cache_dir and self.cache_ttl > 0:
            try:
                os.makedirs(self.cache_dir, exist_ok=True)
                with open(self._cache_path(url), "w", encoding="utf-8") as fh:
                    json.dump(data, fh)
            except OSError:
                pass
        return data

    def ping(self):
        return self._get("/ping")

    def search(self, query):
        data = self._get("/search", {"query": query})
        return data.get("coins", []) if isinstance(data, dict) else []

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
            {"page": 1},
        )


# --------------------------------------------------------------------------
# Solana RPC client
# --------------------------------------------------------------------------

class SolanaClient:
    def __init__(self, rpc_url=DEFAULT_RPC_URL):
        self.rpc_url = rpc_url

    def rpc(self, method, params):
        return http_json(
            self.rpc_url,
            method="POST",
            body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )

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
                    "mint_authority": "unknown",
                    "freeze_authority": "unknown",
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
        return parse_largest_accounts(payload)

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
                [oldest["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}],
            ).get("result") or {}
        except (ApiError, KeyError, TypeError):
            return out
        payer = ((tx.get("meta") or {}).get("feePayer"))
        if not payer:
            return out
        out["deployer"] = payer
        out["known"] = True
        try:
            dsigs = self.rpc("getSignaturesForAddress", [payer, {"limit": 100}]).get("result") or []
            out["deployer_tx_count_observed"] = len(dsigs)
            out["capped"] = len(dsigs) >= 100
            if dsigs and len(dsigs) < 100:
                out["deployer_first_seen"] = dsigs[-1].get("blockTime")
        except ApiError:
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
            return {"m": info.get("m"), "n": len(signers), "signers": signers}
        return None


# --------------------------------------------------------------------------
# Base58 + PDA derivation + Metaplex metadata parsing (pure, no deps)
# --------------------------------------------------------------------------

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {c: i for i, c in enumerate(_B58_ALPHABET)}
METADATA_PROGRAM_ID = "metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s"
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
    digest, bump = find_program_address(
        [b"metadata", program_bytes, b58decode(mint_address)], program_bytes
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
            for _ in range(min(count, 32)):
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

    def top_pools(self, mint_address, limit=10):
        url = (
            f"{self.BASE}/networks/solana/tokens/"
            f"{urllib.parse.quote(mint_address, safe='')}/pools"
            f"?page=1&limit={int(limit)}"
        )
        data = http_json(url)
        return parse_pools(data, mint_address)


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


def parse_top_holders(payload, supply_raw=None):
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
        for key in ("ui_amount", "uiAmount", "amount", "value", "balance"):
            amount = _to_float(e.get(key))
            if amount is not None:
                break
        share = pct
        if share is None and amount is not None and supply_raw:
            try:
                share = amount / float(supply_raw) * 100
            except (TypeError, ValueError, ZeroDivisionError):
                share = None
        accounts.append({"address": address, "ui_amount": amount, "share_pct": share})
    accounts.sort(key=lambda a: a["share_pct"] if a["share_pct"] is not None else (a["ui_amount"] or 0), reverse=True)
    concentration = None
    if accounts and all(a["share_pct"] is not None for a in accounts):
        concentration = {f"top{n}_pct": round(sum(a["share_pct"] for a in accounts[:n]), 2) for n in (1, 5, 10, 20)}
        concentration["accounts_examined"] = len(accounts)
    return accounts, concentration


def parse_mint_account(payload):
    """Pure parser for a getAccountInfo(jsonParsed) response. Testable offline."""
    result = (payload or {}).get("result", {})
    value = result.get("value") if isinstance(result, dict) else None
    if not value:
        return {"exists": False}
    parsed = value.get("data", {}).get("parsed", {}) if isinstance(value.get("data"), dict) else {}
    info = parsed.get("info", {}) if isinstance(parsed, dict) else {}
    decimals = info.get("decimals")
    raw_supply = info.get("supply")
    ui_supply = info.get("supply")  # replaced below when decimals known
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


def resolve_coin(client, query):
    """Return (coin_id, detail_dict). Raises ApiError if unresolvable."""
    try:
        detail = client.coin(query)
        if detail.get("id"):
            return detail["id"], detail
    except ApiError:
        pass
    results = client.search(query)
    if not results:
        raise ApiError(f"CoinGecko search found nothing for {query!r}")
    exact_symbol = [c for c in results if (c.get("symbol") or "").lower() == query.lower()]
    pick = exact_symbol[0] if exact_symbol else results[0]
    coin_id = pick["id"]
    return coin_id, client.coin(coin_id)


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
    points = [(float(p[0]), float(p[1])) for p in (prices or []) if len(p) >= 2]
    if not points:
        return {}
    values = [v for _, v in points]
    first, last = values[0], values[-1]
    # Downsampled price series for chart rendering (dashboard / SVG).
    step = max(1, len(points) // 120)
    series = [[ts, v] for ts, v in points[::step]]
    if series and series[-1] != points[-1]:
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
               extensions=None, concentration=None, creator=None, metadata=None, now_ts=None):
    """Transparent, rule-based flags. Each dict: level/title/detail."""
    flags = []

    def add(level, title, detail):
        flags.append({"level": level, "title": title, "detail": detail})

    if mint_info:
        if not mint_info.get("exists"):
            add("medium", "Solana mint not found",
                "No token mint account exists at the configured Solana address.")
        else:
            freeze = mint_info.get("freeze_authority")
            mint_auth = mint_info.get("mint_authority")
            if freeze:
                add("high", "Freeze authority still active",
                    f"Freeze authority {freeze} can freeze holder accounts.")
            if mint_auth:
                add("medium", "Mint authority still active",
                    f"Mint authority {mint_auth} can create new supply.")
            if not freeze and not mint_auth and freeze != "unknown":
                add("info", "Mint/freeze authorities revoked",
                    "Neither mint nor freeze authority is set on the Solana mint.")
            if mint_info.get("ui_supply") is not None:
                add("info", "Circulating supply (Solana)",
                    f"uiAmount supply is {mint_info['ui_supply']:,.0f}.")
                if snapshot.get("total_supply") and snapshot.get("circulating_supply"):
                    if snapshot["circulating_supply"] < snapshot["total_supply"]:
                        add("low", "Circulating < total supply",
                            "Locked/unreleased supply remains; check unlock schedule.")

    price = snapshot.get("price_usd")
    ath = snapshot.get("ath_usd")
    if price and ath and ath > 0:
        drawdown = (ath - price) / ath * 100
        if drawdown >= 90:
            add("medium", f"{drawdown:.0f}% below all-time high",
                f"ATH ${ath:,.4f} ({snapshot.get('ath_date') or 'date n/a'}) vs now ${price:,.4f}.")
        elif drawdown >= 70:
            add("low", f"{drawdown:.0f}% below all-time high",
                f"ATH ${ath:,.4f} vs now ${price:,.4f}.")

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
                f"24h volume ${volume:,.0f} vs market cap ${mcap:,.0f}.")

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
                "Exits of even modest size will move the price; check pool depth before sizing in.")
        elif total_pool_reserve_usd < 1_000_000:
            add("low", f"Modest total DEX liquidity (${total_pool_reserve_usd:,.0f} across top pools)",
                "Liquidity is workable but not deep.")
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
        elif ename == "tokenMetadata" and estate.get("updateAuthority"):
            add("medium", "Token-2022 metadata is mutable",
                f"Update authority {estate['updateAuthority']} can change name/symbol/URI stored on the mint.")
        elif ename == "mintCloseAuthority" and any(estate.values()):
            add("medium", "Mint close authority set",
                f"Close authority {next(iter(estate.values()))} can close the mint under Token-2022 rules.")
        elif ename == "nonTransferable":
            add("info", "Non-transferable token (Token-2022)",
                "Holders cannot transfer this token between accounts by design (soulbound-style).")
        elif ename == "confidentialTransfer":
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
    if any((e.get("name") == "pausable") for e in exts):
        add("medium", "Pausable extension present",
            "An authority can pause transfers mint-wide under Token-2022 rules.")

    # --- Dilution overhang (FDV vs market cap) ---
    fdv, mcap_val = snapshot.get("fdv_usd"), snapshot.get("market_cap_usd")
    if fdv and mcap_val:
        ratio = fdv / mcap_val
        if ratio >= 10:
            add("medium", f"FDV is {ratio:.1f}x market cap",
                f"Fully diluted valuation {_fmt_usd(fdv, 0)} vs market cap {_fmt_usd(mcap_val, 0)} — large future supply overhang.")
        elif ratio >= 3:
            add("low", f"FDV is {ratio:.1f}x market cap",
                "Meaningful dilution overhang if max supply is ever issued.")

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
                    "Brand-new pool liquidity: price history and exit depth are unproven.")
            elif age_days < 30:
                add("low", f"Oldest top pool is {age_days:.1f} days old",
                    "Young pool by blue-chip standards; treat early prices as fragile.")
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

    # --- Holder concentration (token ACCOUNTS incl. vaults — labelled) ---
    if concentration:
        top10 = concentration.get("top10_pct")
        if top10 is not None and top10 >= 65:
            add("medium", f"Top 10 token accounts hold {top10:.1f}% of supply",
                "Accounts include pool vaults/CEX/vesting wallets, so this is an upper bound — still, exit liquidity is concentrated.")
        elif top10 is not None and top10 >= 40:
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

    if not flags:
        add("info", "No rule-based flags triggered",
            "Absence of flags is not a safety guarantee; this heuristic is limited.")
    return flags


_LEVEL_POINTS = {"high": 25, "medium": 10, "low": 3, "info": 0}


def risk_score(flags):
    score = min(100, sum(_LEVEL_POINTS.get(f["level"], 0) for f in flags))
    if score < 20:
        band = "Low"
    elif score < 50:
        band = "Medium"
    else:
        band = "High"
    return score, band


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
        "authority_details": {},
        "pools": [],
        "pools_source": None,
        "total_pool_reserve_usd": None,
        "comparables": [],
        "onchain_note": None,
        "notes": [],
        "sources": [],
    }
    snapshot = {}
    mint_address = None

    if looks_like_mint(query):
        mint_address = query
        report["notes"].append(
            "Input looks like a Solana mint address; CoinGecko coin lookup skipped."
        )
        if cg_client.api_key:
            try:
                onchain = cg_client.onchain_token("solana", query)
                attrs = ((onchain or {}).get("data") or {}).get("attributes") or {}
                if attrs:
                    snapshot = {
                        "name": attrs.get("name"),
                        "symbol": (attrs.get("symbol") or "").upper() or None,
                        "price_usd": float(attrs["price_usd"]) if attrs.get("price_usd") else None,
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
                "Set COINGECKO_API_KEY (free Demo or Analyst key) to enable the "
                "CoinGecko onchain token lookup for raw mint addresses."
            )
    else:
        coin_id, detail = resolve_coin(cg_client, query)
        report["coin_id"] = coin_id
        snapshot = extract_snapshot(detail)
        mint_address = snapshot.get("solana_mint")
        report["sources"].append(f"https://www.coingecko.com/en/coins/{coin_id}")
        try:
            chart = cg_client.market_chart(coin_id, days=days)
            report["chart"] = chart_stats(chart.get("prices"))
            if report["chart"]:
                report["sources"].append(
                    "CoinGecko /coins/{id}/market_chart (endpoint used by this agent)"
                )
        except ApiError as exc:
            report["notes"].append(f"Market chart unavailable: {exc}")
        # Same-category comparables (best-effort; cap attempts so one slow
        # upstream category endpoint can never hang the whole report).
        for category in (snapshot.get("categories") or [])[:2]:
            slug = slugify(category)
            if not slug:
                continue
            try:
                rows = cg_client.category_markets(slug, per_page=5)
                report["comparables"] = [
                    {
                        "name": r.get("name"),
                        "symbol": (r.get("symbol") or "").upper(),
                        "change_24h_pct": r.get("price_change_percentage_24h"),
                    }
                    for r in rows
                    if isinstance(r, dict)
                ]
                if report["comparables"]:
                    report["notes"].append(f"Comparables from CoinGecko category '{slug}'.")
                break
            except ApiError:
                continue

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

    # Deep checks + pools run CONCURRENTLY (independent RPC/API calls):
    # one slow upstream must never serially stall the whole report.
    # All best-effort, honestly labelled on failure; never fabricated.
    if mint_address:
        from concurrent.futures import ThreadPoolExecutor

        supply_ui = (report["mint"] or {}).get("ui_supply")
        supply_raw = (report["mint"] or {}).get("supply_raw")
        mint_block = report["mint"] or {}

        def _task_concentration():
            notes = []
            if cg_client.api_key:
                try:
                    th_accounts, th_conc = parse_top_holders(
                        cg_client.onchain_top_holders("solana", mint_address), supply_raw=supply_raw
                    )
                    if th_conc:
                        return th_accounts[:10], th_conc, "CoinGecko Onchain top_holders API", notes
                except ApiError as exc:
                    notes.append(f"CoinGecko top_holders unavailable ({exc}); falling back to Solana RPC.")
            try:
                largest_all = sol_client.largest_accounts(mint_address)
                if largest_all:
                    return (largest_all[:10], concentration_stats(largest_all, supply_ui),
                            "Solana RPC getTokenLargestAccounts (token accounts incl. vaults)", notes)
            except ApiError as exc:
                notes.append(f"Largest-accounts lookup unavailable: {exc}")
            return [], None, None, notes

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
                detail = sol_client.authority_detail(addr) if addr else None
                if detail:
                    details[label] = detail
            return details

        def _task_pools():
            notes = []
            pools = []
            source = None
            if cg_client.api_key:
                try:
                    pools = parse_pools(cg_client.onchain_pools("solana", mint_address), mint_address)
                    if pools:
                        source = "CoinGecko Onchain API (/onchain/networks/solana/tokens/{address}/pools)"
                except ApiError as exc:
                    notes.append(f"CoinGecko onchain pools unavailable ({exc}); using fallback.")
            if not pools:
                try:
                    pools = GeckoTerminalClient().top_pools(mint_address, limit=10)
                    if pools:
                        source = "GeckoTerminal public API (CoinGecko) — no CoinGecko key used for pools"
                except ApiError as exc:
                    notes.append(f"Pool data unavailable from both sources: {exc}")
            return pools, source, notes

        with ThreadPoolExecutor(max_workers=5) as executor:
            fut_conc = executor.submit(_task_concentration)
            fut_creator = executor.submit(_task_creator)
            fut_metadata = executor.submit(_task_metadata)
            fut_auth = executor.submit(_task_authority_details)
            fut_pools = executor.submit(_task_pools)
            largest_accounts, concentration, conc_source, conc_notes = fut_conc.result()
            report["largest_accounts"] = largest_accounts
            report["concentration"] = concentration
            report["concentration_source"] = conc_source
            report["notes"].extend(conc_notes)
            creator, creator_notes = fut_creator.result()
            report["creator"] = creator
            report["notes"].extend(creator_notes)
            metadata, metadata_notes = fut_metadata.result()
            report["metadata"] = metadata
            report["notes"].extend(metadata_notes)
            report["authority_details"] = fut_auth.result()
            pools, pools_source, pools_notes = fut_pools.result()
            report["notes"].extend(pools_notes)
            if pools:
                report["pools"] = pools[:10]
                report["pools_source"] = pools_source
                report["total_pool_reserve_usd"] = sum(p["reserve_usd"] or 0 for p in report["pools"])
                report["sources"].append(f"Top pools via {pools_source}")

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
    )
    score, band = risk_score(flags)
    report["flags"] = flags
    report["score"] = score
    report["band"] = band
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
        else:
            sentences.append(
                "On Solana, neither mint nor freeze authority is set on this mint — "
                "supply and balances cannot be expanded or frozen by an authority key."
            )

    price, ath = snap.get("price_usd"), snap.get("ath_usd")
    if price and ath and ath > 0:
        drawdown = (ath - price) / ath * 100
        sentences.append(f"The price sits {drawdown:.0f}% below its all-time high of ${ath:,.4f}.")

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
    pool_dates = sorted(p.get("created_at") for p in (report.get("pools") or []) if p.get("created_at"))
    if pool_dates:
        sentences.append(f"The oldest of its top pools dates to {pool_dates[0][:10]}.")
    sentences.append(
        "No cause for any move is asserted here — these figures describe what the "
        "data shows, with sources listed below."
    )
    return sentences


def build_compare(queries, cg_client, sol_client, days=7):
    """Build one report per query (compare mode). Failures become error rows."""
    reports = []
    for q in queries:
        try:
            reports.append(build_report(q, cg_client, sol_client, days=days))
        except ApiError as exc:
            reports.append({"query": q, "error": str(exc), "snapshot": {}, "flags": [],
                            "score": None, "band": "n/a", "mint": None, "chart": {}})
    return reports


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
    if curr_mint.get("exists") and not prev_mint.get("freeze_authority") and curr_mint.get("freeze_authority"):
        alerts.append("CRITICAL: freeze authority APPEARED on the mint since last check")
    if curr_mint.get("exists") and not prev_mint.get("mint_authority") and curr_mint.get("mint_authority"):
        alerts.append("CRITICAL: mint authority APPEARED on the mint since last check")
    prev_reserve, curr_reserve = prev.get("total_pool_reserve_usd"), curr.get("total_pool_reserve_usd")
    if prev_reserve and curr_reserve:
        drop = (prev_reserve - curr_reserve) / prev_reserve * 100
        if drop >= 25:
            alerts.append(f"LIQUIDITY -{drop:.1f}% across top pools (${prev_reserve:,.0f} -> ${curr_reserve:,.0f})")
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
            lines.append(f"| {rep['query']} | ERROR | | | | | | {rep['error'][:80]} |")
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

def _fmt_usd(value, digits=2):
    if value is None:
        return "n/a"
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
                detail = ", ".join(f"{k}={v}" for k, v in list(state.items())[:3]) or "enabled"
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
                lines.append(f"  - #{rank} `{acct.get('address')}` — {acct.get('ui_amount'):,.0f} ({share:.2f}%)"
                             if isinstance(acct.get("ui_amount"), (int, float)) else f"  - #{rank} `{acct.get('address')}`")
        if creator:
            if creator.get("known"):
                lines.append(
                    f"- Creator fingerprint: minted by `{creator.get('deployer')}` "
                    f"(creation tx {creator.get('creation_signature') or 'n/a'}), "
                    f"{creator.get('deployer_tx_count_observed')} signer txs observed"
                    f"{' (capped page)' if creator.get('capped') else ''}"
                )
            else:
                lines.append(f"- Creator fingerprint: unknown — {creator.get('note') or 'creation tx not traceable within RPC caps'}")
        if metadata:
            if metadata.get("exists"):
                lines.append(
                    f"- Metaplex metadata (PDA `{metadata.get('pda')}`): name={metadata.get('name')!r} "
                    f"symbol={metadata.get('symbol')!r} mutable={metadata.get('is_mutable')} "
                    f"update_authority=`{metadata.get('update_authority')}`"
                )
            else:
                lines.append("- Metaplex metadata: no metadata PDA found for this mint")
        for label, detail in (report.get("authority_details") or {}).items():
            lines.append(f"- {label} authority is an SPL multisig: {detail.get('m')}-of-{detail.get('n')} signers required")
        lines.append("")

    lines += ["## Solana mint checks (JSON-RPC getAccountInfo, jsonParsed)", ""]
    if mint.get("exists"):
        lines += [
            f"- Supply (uiAmount): {mint.get('ui_supply')}",
            f"- Decimals: {mint.get('decimals')}",
            f"- Mint authority: `{mint.get('mint_authority')}`",
            f"- Freeze authority: `{mint.get('freeze_authority')}`",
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
