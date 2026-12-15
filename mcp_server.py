#!/usr/bin/env python3
"""MCP (Model Context Protocol) stdio server exposing the due-diligence agent.

Other agents (Claude Desktop, Cursor, Codex, custom workers) can call:

  analyze_token           full grounded report for one token
  compare_tokens          side-by-side comparison of 2+ tokens
  check_swap_price_guard  pre-trade ALLOW/WARN/BLOCK gate for a quoted swap
  wallet_check            holdings of a wallet, largest few fully scored

Stdlib only, JSON-RPC 2.0 over stdin/stdout (one message per line).
Run:  python mcp_server.py          (then point your MCP client at it)

Claude Desktop config example:
  {"mcpServers": {"token-diligence": {
      "command": "python",
      "args": ["C:/path/to/long-tail-token-diligence-agent/mcp_server.py"]}}}
"""

from __future__ import annotations

import json
import os
import sys

from agent import load_dotenv
from diligence import (
    DEFAULT_RPC_URL,
    ApiError,
    CoingeckoClient,
    SolanaClient,
    build_compare,
    build_report,
    build_wallet_report,
    evaluate_price_guard,
    investigate,
    ai_investigate,
    jupiter_quote_for_trade,
    summarize_transaction,
    looks_like_mint,
    render_compare_markdown,
    render_markdown,
)

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "token-due-diligence-agent", "version": "1.0.0"}

TOOLS = [
    {
        "name": "analyze_token",
        "description": "Full grounded due-diligence report for one Solana token (CoinGecko market data + Solana RPC mint/Token-2022/holder/metadata checks, explainable risk score).",
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                      "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "CoinGecko coin id, ticker/name, or Solana mint address"},
                "days": {"type": "integer", "description": "Chart window in days (default 7)", "default": 7},
            },
            "required": ["query"],
        },
    },
    {
        "name": "compare_tokens",
        "description": "Side-by-side risk comparison table for 2 or more tokens.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                      "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "queries": {"type": "array", "items": {"type": "string"},
                            "description": "Token queries (coin ids, tickers, or mint addresses)"},
                "days": {"type": "integer", "description": "Chart window in days (default 7)", "default": 7},
            },
            "required": ["queries"],
        },
    },
    {
        "name": "check_swap_price_guard",
        "description": "Pre-trade swap gate: compare a quoted execution price against the CoinGecko reference price and deepest-pool slippage; returns ALLOW/WARN/BLOCK with reasons.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                      "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Token to guard (coin id, ticker, or mint)"},
                "quoted_price_usd": {"type": "number", "description": "Execution price quoted by your venue/aggregator (USD per token)"},
                "trade_size_usd": {"type": "number", "description": "Intended trade size in USD", "default": 1000},
            },
            "required": ["query", "quoted_price_usd"],
        },
    },
    {
        "name": "wallet_check",
        "description": "Check a Solana wallet: list its SPL/Token-2022 holdings and fully score the largest few (read-only, nothing signed).",
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                      "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "address": {"type": "string", "description": "Wallet public key (base58)"},
                "max_full": {"type": "integer", "description": "Max holdings to fully evaluate (default 5)", "default": 5},
            },
            "required": ["address"],
        },
    },
    {
        "name": "analyze_transaction",
        "description": "Transaction forensics: summarize one Solana transaction (fee payer, programs, system transfers, token balance changes).",
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "signature": {"type": "string", "description": "Transaction signature (base58)"},
            },
            "required": ["signature"],
        },
    },
    {
        "name": "ask_investigator",
        "description": "Ask a grounded question about a token report (developer, clusters, liquidity, red flags). Answers cite only report evidence.",
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Token query (coin id, ticker, or mint)"},
                "question": {"type": "string", "description": "Natural-language question about the token"},
            },
            "required": ["query", "question"],
        },
    },
]


def _clients():
    load_dotenv()
    _cache_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
    cg = CoingeckoClient(api_key=os.environ.get("COINGECKO_API_KEY"), cache_dir=_cache_dir)
    sol = SolanaClient(rpc_url=os.environ.get("SOLANA_RPC_URL", DEFAULT_RPC_URL))
    return cg, sol


def _summary(report):
    snap = report.get("snapshot", {}) or {}
    return {
        "query": report.get("query"),
        "name": snap.get("name"),
        "symbol": snap.get("symbol"),
        "price_usd": snap.get("price_usd"),
        "market_cap_usd": snap.get("market_cap_usd"),
        "score": report.get("score"),
        "band": report.get("band"),
        "top_flags": [f"{f.get('level')}: {f.get('title')}" for f in (report.get("flags") or [])[:5]],
    }


def _tool_result(text, structured=None, is_error=False):
    result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if structured is not None:
        result["structuredContent"] = structured
    return result


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and v == v and v not in (float("inf"), float("-inf"))


def _clamp_days(v):
    """Strict days: None->7 default; invalid/non-finite/non-integer -> None."""
    if v is None:
        return 7
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    if isinstance(v, float) and not v.is_integer():
        return None
    return min(90, max(1, int(v)))


def handle_message(msg, build_fn=None, compare_fn=None, wallet_fn=None, tx_fn=None):
    """Pure-ish JSON-RPC dispatcher. Returns response dict or None (notification)."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid request"}}
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32602, "message": "params must be an object"}}
    if method is None:
        if "result" in msg or "error" in msg:
            return None  # a response from the client: ignore
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32600, "message": "invalid request: missing method"}}
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32600, "message": "invalid request: method must be a string"}}

    def respond(result):
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def fail(code, message):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}

    cg = sol = None

    def clients():
        nonlocal cg, sol
        if cg is None:
            cg, sol = _clients()
        return cg, sol

    try:
        if method == "initialize":
            return respond({
                "protocolVersion": params.get("protocolVersion")
                if params.get("protocolVersion") in ("2024-11-05", "2025-03-26", "2025-06-18")
                else PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            })
        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return respond({})
        if method == "tools/list":
            return respond({"tools": TOOLS})
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return fail(-32602, "arguments must be an object")
            if name == "analyze_token":
                _q_raw = args.get("query")
                if not isinstance(_q_raw, str) or not _q_raw.strip() or len(_q_raw.strip()) > 200:
                    return fail(-32602, "query must be a non-empty string")
                query = _q_raw.strip()
                if not query:
                    return respond(_tool_result("analyze_token requires 'query'", is_error=True))
                days = _clamp_days(args.get("days"))
                if days is None:
                    return fail(-32602, "days must be an integer 1..90")
                if build_fn is not None:
                    report = build_fn(query, days)
                else:
                    c, s = clients()
                    report = build_report(query, c, s, days=days)
                return respond(_tool_result(render_markdown(report), _summary(report)))
            if name == "compare_tokens":
                raw_queries = args.get("queries")
                if not isinstance(raw_queries, list) or not all(isinstance(q, str) for q in raw_queries) \
                        or len(raw_queries) > 10:
                    return fail(-32602, "compare_tokens requires 'queries' to be a list of at most 10 strings")
                queries = [q.strip() for q in raw_queries if q.strip()]
                if len(queries) < 2:
                    return respond(_tool_result("compare_tokens requires at least 2 queries", is_error=True))
                days = _clamp_days(args.get("days"))
                if days is None:
                    return fail(-32602, "days must be an integer 1..90")
                if compare_fn is not None:
                    reports = compare_fn(queries, days)
                else:
                    c, s = clients()
                    reports = build_compare(queries, c, s, days=days)
                summaries = [_summary(r) if not r.get("error") else {"query": r.get("query"), "error": r.get("error")}
                             for r in reports]
                return respond(_tool_result(render_compare_markdown(reports), {"tokens": summaries}))
            if name == "check_swap_price_guard":
                _q_raw = args.get("query")
                if not isinstance(_q_raw, str) or not _q_raw.strip() or len(_q_raw.strip()) > 200:
                    return fail(-32602, "query must be a non-empty string")
                query = _q_raw.strip()
                quoted = args.get("quoted_price_usd")
                trade = args.get("trade_size_usd", 1000)
                if not _is_number(quoted) or not _is_number(trade):
                    return fail(-32602, "quoted_price_usd and trade_size_usd must be finite numbers")
                if not query or quoted is None:
                    return respond(_tool_result(
                        "check_swap_price_guard requires 'query' and 'quoted_price_usd'", is_error=True))
                if build_fn is not None:
                    report = build_fn(query, 7)
                else:
                    c, s = clients()
                    report = build_report(query, c, s, days=7)
                guard = evaluate_price_guard(
                    report, float(quoted), float(trade),
                    side="sell" if str(args.get("side") or "buy").lower() == "sell" else "buy",
                    jupiter_quote=jupiter_quote_for_trade(report, float(trade)))
                lines = [
                    f"Swap price-guard for {query}: {guard['verdict']}",
                    f"Spot (CoinGecko): ${guard['spot_usd']} · Quoted: ${guard['quoted_usd']}",
                    f"Deviation: {guard['deviation_pct']}% · Est. impact: {guard['estimated_impact_pct']}%",
                    f"Max safe trade: ${guard['max_safe_trade_usd']} · Token risk: {guard['score']}/100 {guard['band']}",
                    "Reasons:",
                ] + [f"- {r}" for r in guard["reasons"]]
                return respond(_tool_result("\n".join(lines), guard))
            if name == "wallet_check":
                _addr_raw = args.get("address")
                if not isinstance(_addr_raw, str) or not _addr_raw.strip():
                    return fail(-32602, "address must be a non-empty string")
                address = _addr_raw.strip()
                if not looks_like_mint(address):
                    return respond(_tool_result("wallet_check requires a base58 wallet address", is_error=True))
                try:
                    max_full = min(10, max(0, int(args.get("max_full", 5))))
                except (TypeError, ValueError):
                    return fail(-32602, "max_full must be an integer 0..10")
                if wallet_fn is not None:
                    wallet_report = wallet_fn(address, max_full)
                else:
                    c, s = clients()
                    wallet_report = build_wallet_report(address, c, s, max_full=max_full)
                lines = [f"Wallet {address}: {len(wallet_report.get('holdings') or [])} holdings, "
                         f"{wallet_report.get('evaluated_count')} fully evaluated"]
                for h in wallet_report.get("holdings") or []:
                    label = h.get("symbol") or h.get("mint")
                    verdict = (f"error: {h.get('error')}" if h.get("error")
                             else f"{h.get('score')}/100 {h.get('band')}" if h.get("evaluated")
                             else "not evaluated")
                    lines.append(f"- {label}: uiAmount={h.get('ui_amount')} risk={verdict}")
                return respond(_tool_result("\n".join(lines), wallet_report))
            if name == "analyze_transaction":
                sig = args.get("signature")
                if not isinstance(sig, str) or not (32 <= len(sig.strip()) <= 128):
                    return fail(-32602, "signature must be a base58 transaction signature string")
                sig = sig.strip()
                if tx_fn is not None:
                    tx_payload = tx_fn(sig)
                else:
                    _c, s = clients()
                    try:
                        tx_payload = s.rpc(
                            "getTransaction",
                            [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
                        ).get("result")
                    except ApiError as exc:
                        return respond(_tool_result(f"upstream API error: {exc}", is_error=True))
                if not tx_payload:
                    return respond(_tool_result(f"transaction not found: {sig}", is_error=True))
                summary = summarize_transaction(tx_payload)
                lines = [
                    f"Transaction {sig}",
                    f"Slot: {summary['slot']} · Block time: {summary['block_time']} · Fee payer: {summary['fee_payer']}",
                    f"Fee: {summary['fee_lamports']} lamports · Error: {summary['error'] or 'none'}",
                    f"Programs: {', '.join(summary['programs'])}",
                ]
                lines += [f"Transfer: {t['lamports']} lamports {t['source']} -> {t['destination']}"
                          for t in summary["system_transfers"]]
                lines += [f"Token change: {c['account']} {c['mint']}: {c['pre_ui']} -> {c['post_ui']} (Δ {c['delta_ui']})"
                          for c in summary["token_balance_changes"]][:20]
                return respond(_tool_result("\n".join(lines), summary))
            if name == "ask_investigator":
                _q_raw = args.get("query")
                if not isinstance(_q_raw, str) or not _q_raw.strip() or len(_q_raw.strip()) > 200:
                    return fail(-32602, "query must be a non-empty string (max 200 chars)")
                question = args.get("question")
                if not isinstance(question, str) or not question.strip() or len(question.strip()) > 500:
                    return fail(-32602, "question must be a non-empty string (max 500 chars)")
                if build_fn is not None:
                    report = build_fn(_q_raw.strip(), 7)
                else:
                    c, s = clients()
                    report = build_report(_q_raw.strip(), c, s, days=7)
                answer = ai_investigate(report, question.strip()) or investigate(report, question.strip())
                return respond(_tool_result(
                    f"Q: {question.strip()}\nA: {answer}",
                    {"question": question.strip(), "answer": answer,
                     "score": report.get("score"), "band": report.get("band")}))
            return respond(_tool_result(f"unknown tool: {name}", is_error=True))
        return fail(-32601, f"method not found: {method}")
    except ApiError as exc:
        return respond(_tool_result(f"upstream API error: {exc}", is_error=True))
    except Exception as exc:  # keep the server alive; report as tool error
        return respond(_tool_result(f"internal error: {exc}", is_error=True))


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            sys.stdout.write(json.dumps({
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "parse error"},
            }) + "\n")
            sys.stdout.flush()
            continue
        response = handle_message(msg)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
