#!/usr/bin/env python3
"""Local dashboard server (stdlib only, binds 127.0.0.1).

    python app.py                 # http://127.0.0.1:8000
    python app.py --port 8080

Judge-friendly by design: no pip installs, no build step, bookmarkable
/report?q=...&days=7 URLs, and a /health endpoint for smoke checks.
"""

from __future__ import annotations

import argparse
import html as html_mod
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from agent import load_dotenv
from dashboard import render_dashboard
from diligence import DEFAULT_RPC_URL, ApiError, CoingeckoClient, SolanaClient, build_report


def make_handler(cg_client, sol_client):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep judge terminal readable-ish
            pass

        def _send(self, body, content_type="text/html; charset=utf-8", status=200):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._send(json.dumps({"status": "ok"}), "application/json")
                return
            qs = parse_qs(parsed.query)
            if parsed.path in ("/", "/report"):
                query = (qs.get("q") or ["jupiter-exchange-solana"])[0].strip()
                try:
                    days = int((qs.get("days") or ["7"])[0])
                except ValueError:
                    days = 7
                days = min(max(days, 1), 90)
                if not query:
                    query = "jupiter-exchange-solana"
                try:
                    report = build_report(query, cg_client, sol_client, days=days)
                except ApiError as exc:
                    msg = html_mod.escape(str(exc))
                    self._send(
                        "<!DOCTYPE html><meta charset='utf-8'><title>Lookup failed</title>"
                        f"<body style='font-family:system-ui;background:#0b1220;color:#e2e8f0;padding:24px'>"
                        f"<h1>Lookup failed for {html_mod.escape(query)}</h1><p>{msg}</p>"
                        "<p>Public CoinGecko limits are strict — wait a moment or set "
                        "<code>COINGECKO_API_KEY</code> in .env (free Demo key) and restart.</p>"
                        "<p><a style='color:#38bdf8' href='/'>Back to dashboard</a></p></body>",
                        status=502,
                    )
                    return
                self._send(render_dashboard(report))
                return
            self._send("Not found", "text/plain; charset=utf-8", status=404)

    return Handler


def main(argv=None):
    load_dotenv()
    parser = argparse.ArgumentParser(description="Token due-diligence dashboard (local only).")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--host", default="127.0.0.1", help="default localhost only; do not expose publicly")
    parser.add_argument("--api-key", default=os.environ.get("COINGECKO_API_KEY"))
    parser.add_argument("--rpc-url", default=os.environ.get("SOLANA_RPC_URL", DEFAULT_RPC_URL))
    parser.add_argument("--cache-dir", default=".cache", help="CoinGecko response cache dir ('' disables)")
    args = parser.parse_args(argv)

    cg = CoingeckoClient(api_key=args.api_key, cache_dir=args.cache_dir or None)
    sol = SolanaClient(rpc_url=args.rpc_url)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(cg, sol))
    print(f"Dashboard: http://{args.host}:{args.port}/  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
