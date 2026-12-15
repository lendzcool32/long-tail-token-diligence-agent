#!/usr/bin/env python3
"""CLI entry point: Solana token due-diligence agent.

Usage:
    python agent.py solana
    python agent.py jupiter-exchange-solana
    python agent.py <SOLANA_MINT_ADDRESS> [--days 7] [--out MEMO.md]
    python agent.py solana jupiter-exchange-solana bonk --compare
    python agent.py jupiter-exchange-solana --html-out dashboard.html
    python agent.py jupiter-exchange-solana --watch --interval 60
    python agent.py jupiter-exchange-solana --watch --interval 5 --max-checks 3

Environment:
    COINGECKO_API_KEY   Optional free Demo/Analyst key (x-cg-demo-api-key).
    SOLANA_RPC_URL      Optional; defaults to https://api.mainnet-beta.solana.com
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

from diligence import (
    DEFAULT_RPC_URL,
    ApiError,
    CoingeckoClient,
    SolanaClient,
    build_compare,
    build_report,
    build_wallet_report,
    evaluate_alerts,
    evaluate_price_guard,
    b58decode,
    http_json,
    investigate,
    ai_investigate,
    jupiter_quote_for_trade,
    summarize_transaction,
    render_compare_markdown,
    render_markdown,
)


def load_dotenv(path=".env"):
    """Tiny .env loader (KEY=VALUE per line) so no packages are needed."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _post_webhook(url, query, alerts):
    """POST watch alerts to a webhook (Discord-compatible `content` field)."""
    text = "\n".join([f"⚠ Token watch alert: {query}"] + [f"- {a}" for a in alerts])
    return http_json(url, method="POST",
                     body={"content": text, "text": text, "alerts": list(alerts), "query": query},
                     timeout=10, retries=1)


def run_watch(query, cg, sol, *, days, interval, max_checks, log_path="watch-events.jsonl", webhook_url=None):
    """Poll build_report on an interval; print + log alerts. Ctrl+C stops."""
    cg.cache_ttl = 0  # monitor must see fresh prices, not cache
    prev = None
    checks = 0
    print(f"[watch] {query} every {interval}s"
          + (f", {max_checks} checks" if max_checks else ", until Ctrl+C"), flush=True)
    while True:
        checks += 1
        try:
            report = build_report(query, cg, sol, days=days)
        except ApiError as exc:
            print(f"[{_now()}] check #{checks}: ERROR {exc}", flush=True)
            report = None
        if report is not None:
            alerts = evaluate_alerts(prev, report)
            snap = report.get("snapshot", {}) or {}
            print(f"[{_now()}] check #{checks}: {snap.get('name') or query} "
                  f"price={snap.get('price_usd')} score={report.get('score')} "
                  f"band={report.get('band')} pools=${report.get('total_pool_reserve_usd')}",
                  flush=True)
            for alert in alerts:
                print(f"  ALERT: {alert}", flush=True)
            if webhook_url and alerts:
                try:
                    _post_webhook(webhook_url, query, alerts)
                except Exception as exc:
                    print(f"[watch] webhook failed: {exc}", file=sys.stderr, flush=True)
            with open(log_path, "a", encoding="utf-8-sig") as fh:
                fh.write(json.dumps({"ts": _now(), "query": query, "checks": checks,
                                     "alerts": alerts, "score": report.get("score"),
                                     "band": report.get("band"),
                                     "price_usd": snap.get("price_usd")}) + "\n")
            prev = report
        if max_checks and checks >= max_checks:
            print(f"[watch] done after {checks} checks; events in {log_path}")
            return 0
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[watch] stopped by user")
            return 0


def main(argv=None):
    load_dotenv()
    parser = argparse.ArgumentParser(
        description="Token due-diligence agent: CoinGecko market data + Solana mint checks."
    )
    parser.add_argument(
        "query",
        nargs="*",
        help="CoinGecko coin id (e.g. solana), ticker/name, or Solana mint address. "
        "Multiple values require --compare. Not needed with --wallet/--sample.",
    )
    parser.add_argument("--wallet", default=None, metavar="ADDRESS",
                        help="Wallet mode: check a wallet's holdings (largest few fully scored)")
    parser.add_argument("--sample", action="store_true",
                        help="Offline SAMPLE fixture report (no live API calls)")
    parser.add_argument("--price-guard", type=float, default=None, metavar="QUOTED_USD",
                        help="Also run the swap price-guard vs this quoted USD price")
    parser.add_argument("--trade-usd", type=float, default=1000.0,
                        help="Trade size USD for --price-guard (default 1000)")
    parser.add_argument("--side", choices=["buy", "sell"], default="buy",
                        help="Trade side for --price-guard (default buy)")
    parser.add_argument("--tx", default=None, metavar="SIGNATURE",
                        help="Transaction forensics: summarize one transaction signature and exit")
    parser.add_argument("--investigate", default=None, metavar="QUESTION",
                        help="Ask the investigator about the token report (evidence-based answer)")
    parser.add_argument("--compare", action="store_true",
                        help="Compare all queries side-by-side (needs >= 2 queries)")
    parser.add_argument("--days", type=int, default=7, help="Market-chart window in days (default 7)")
    parser.add_argument("--out", default="memo.md", help="Markdown output path (default memo.md)")
    parser.add_argument("--json-out", default=None, help="Also write the structured report as JSON")
    parser.add_argument("--html-out", default=None,
                        help="Also write a self-contained HTML dashboard page")
    parser.add_argument("--watch", action="store_true",
                        help="Monitor mode: poll repeatedly and alert on price/risk/authority/liquidity changes")
    parser.add_argument("--interval", type=int, default=60, help="Watch poll interval seconds (default 60)")
    parser.add_argument("--max-checks", type=int, default=0,
                        help="Watch: stop after N checks (default 0 = run until Ctrl+C)")
    parser.add_argument("--webhook-url", default=os.environ.get("WATCH_WEBHOOK_URL"),
                        help="Watch: POST alerts to this webhook URL (Discord-compatible; else WATCH_WEBHOOK_URL env)")
    parser.add_argument("--api-key", default=os.environ.get("COINGECKO_API_KEY"),
                        help="CoinGecko API key (else COINGECKO_API_KEY env / .env)")
    parser.add_argument("--rpc-url", default=os.environ.get("SOLANA_RPC_URL", DEFAULT_RPC_URL),
                        help="Solana JSON-RPC URL (else SOLANA_RPC_URL env)")
    parser.add_argument("--cache-dir",
                        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache"),
                        help="CoinGecko response cache dir, '' disables (default: repo-anchored .cache)")
    args = parser.parse_args(argv)

    if args.wallet and (args.query or args.compare or args.watch or args.sample):
        parser.error("--wallet cannot be combined with query/--compare/--watch/--sample")
    if args.sample and (args.query or args.compare or args.watch):
        parser.error("--sample cannot be combined with query/--compare/--watch")
    if args.tx and (args.query or args.wallet or args.sample or args.compare or args.watch):
        parser.error("--tx cannot be combined with query/--wallet/--sample/--compare/--watch")
    if not args.wallet and not args.sample and not args.tx and not args.query:
        parser.error("query required (or use --wallet ADDRESS / --sample / --tx SIG)")
    if args.compare and len(args.query) < 2:
        parser.error("--compare needs at least 2 queries")
    if not args.compare and len(args.query) > 1:
        parser.error("multiple queries require --compare (or use the dashboard)")
    if args.watch and args.compare:
        parser.error("--watch takes a single query")
    if args.price_guard is not None and (args.compare or args.watch or args.wallet):
        parser.error("--price-guard needs a single token query (or --sample)")

    cg = CoingeckoClient(api_key=args.api_key, cache_dir=args.cache_dir or None)
    sol = SolanaClient(rpc_url=args.rpc_url)

    if args.tx:
        try:
            _sig_ok = len(b58decode(args.tx.strip())) == 64
        except Exception:
            _sig_ok = False
        if not _sig_ok:
            print("error: That doesn't look like a Solana transaction signature "
                  "(expected an ~88-char base58 signature).", file=sys.stderr)
            return 2
        try:
            _tx = sol.rpc(
                "getTransaction",
                [args.tx, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
            ).get("result")
        except ApiError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not _tx:
            print(f"error: transaction not found: {args.tx}", file=sys.stderr)
            return 2
        _s = summarize_transaction(_tx)
        _lines = [
            f"Transaction {args.tx}",
            f"Slot: {_s['slot']} · Block time: {_s['block_time']} · Fee payer: {_s['fee_payer']}",
            f"Fee: {_s['fee_lamports']} lamports · Error: {_s['error'] or 'none'}",
            f"Programs: {', '.join(_s['programs'])}",
        ]
        _lines += [f"Transfer: {_t['lamports']} lamports {_t['source']} -> {_t['destination']}"
                   for _t in _s["system_transfers"]]
        _lines += [f"Token change: {_c['account']} {_c['mint']}: {_c['pre_ui']} -> {_c['post_ui']} (Δ {_c['delta_ui']})"
                   for _c in _s["token_balance_changes"]]
        _text = "\n".join(_lines) + "\n"
        print(_text)
        if args.out:
            with open(args.out, "w", encoding="utf-8-sig") as fh:
                fh.write(_text)
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8-sig") as fh:
                json.dump(_s, fh, indent=2, default=str)
        return 0

    if args.watch:
        return run_watch(args.query[0], cg, sol, days=args.days,
                         interval=max(args.interval, 1), max_checks=args.max_checks,
                         webhook_url=args.webhook_url)

    if not args.sample:
        print("Fetching CoinGecko + Solana data (public limits: ~2-15s)…", file=sys.stderr)
    try:
        if args.wallet:
            payload = build_wallet_report(args.wallet, cg, sol)
            _lines = [f"# Wallet check — {args.wallet}", "",
                      f"{payload.get('holdings_total') or len(payload.get('holdings') or [])} holdings · "
                      f"{payload.get('evaluated_count')} fully evaluated (ranked by {payload.get('ranking') or 'ui_amount'})"
                      + (f" · showing top {len(payload.get('holdings') or [])}" if payload.get("truncated") else "") + ",", "",
                      "| Token | UI amount | Price | Risk |", "|---|---:|---:|---|"]
            for _h in payload.get("holdings") or []:
                _label = _h.get("symbol") or _h.get("name") or _h.get("mint")
                _risk = (f"{_h.get('score')}/100 {_h.get('band')}"
                         if _h.get("evaluated") and not _h.get("error")
                         else ("error" if _h.get("error") else "not evaluated"))
                _price = f"${_h['price_usd']}" if isinstance(_h.get("price_usd"), (int, float)) else "n/a"
                _lines.append(f"| {_label} | {_h.get('ui_amount')} | {_price} | {_risk} |")
            if payload.get("ranking"):
                _lines.append(f"\nRanked by: {payload['ranking']}")
            for _err in payload.get("errors") or []:
                _lines.append(f"RPC error (holdings may be incomplete): {_err}")
            text = "\n".join(_lines) + "\n"
        elif args.sample:
            from dashboard import sample_report

            payload = sample_report()
            text = render_markdown(payload)
        elif args.compare:
            reports = build_compare(args.query, cg, sol, days=args.days)
            text = render_compare_markdown(reports)
            payload = reports
        else:
            payload = build_report(args.query[0], cg, sol, days=args.days)
            text = render_markdown(payload)
    except ApiError as exc:
        if "no exact" in str(exc) or "404" in str(exc):
            _qname = args.query[0] if args.query else "?"
            print(f"error: No token matched '{_qname}'. Check the spelling or paste the mint address.",
                  file=sys.stderr)
        else:
            print(f"error: {exc}", file=sys.stderr)
            print("hint: CoinGecko public limits are strict; set a free key via "
                  "COINGECKO_API_KEY (see .env.example) and wait/retry.", file=sys.stderr)
        if args.out and not args.compare and not args.wallet and not args.sample and args.query:
            try:
                # Distinct error path: never clobber a previous good memo/example.
                err_path = args.out[:-3] + ".error.md" if args.out.endswith(".md") else args.out + ".error.md"
                with open(err_path, "w", encoding="utf-8-sig") as fh:
                    fh.write(f"# Lookup failed — {args.query[0]}\n\n{exc}\n\n"
                             "Hint: public API limits are strict. Wait a minute and retry, set a free "
                             "COINGECKO_API_KEY in .env, or run `python agent.py --sample` for the offline demo.\n")
                print(f"[wrote error memo to {err_path}]", file=sys.stderr)
            except OSError:
                pass
        return 2

    if args.price_guard is not None and isinstance(payload, dict):
        payload["price_guard"] = evaluate_price_guard(
            payload, args.price_guard, args.trade_usd, side=args.side,
            jupiter_quote=jupiter_quote_for_trade(payload, args.trade_usd))
        _g = payload["price_guard"]
        def _gv(v):
            return "n/a" if v is None else str(v)

        text += (f"\n## Swap price-guard: {_g['verdict']}\n\n"
                 f"Spot ${_gv(_g['spot_usd'])} · Quoted ${_gv(_g['quoted_usd'])} · "
                 f"Adverse deviation {_gv(_g['deviation_pct'])}% · Est. impact {_gv(_g['estimated_impact_pct'])}% · "
                 f"Max safe trade ${_gv(_g['max_safe_trade_usd'])}\n\n"
                 + "\n".join(f"- {r}" for r in _g["reasons"]) + "\n")

    if args.investigate and isinstance(payload, dict):
        _ans = None
        try:
            _ans = ai_investigate(payload, args.investigate)
        except Exception:
            _ans = None
        text += (f"\n## Investigator\nQ: {args.investigate}\n"
                 f"{_ans or investigate(payload, args.investigate)}\n")

    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8-sig") as fh:
            fh.write(text)
        print(f"[wrote {args.out}]", file=sys.stderr)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8-sig") as fh:
            json.dump(payload, fh, indent=2, default=str)
        print(f"[wrote {args.json_out}]", file=sys.stderr)
    if args.html_out and not args.compare:
        from dashboard import render_dashboard

        with open(args.html_out, "w", encoding="utf-8-sig") as fh:
            fh.write(render_dashboard(payload))
        print(f"[wrote {args.html_out}]", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
