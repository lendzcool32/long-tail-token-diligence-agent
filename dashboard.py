"""HTML dashboard rendering for a diligence report.

Pure functions (report dict -> HTML string) so the same renderer powers
the live server (app.py), static HTML exports (--html-out), and tests.
All report-derived strings are HTML-escaped; the page uses no external
assets (inline CSS, server-generated inline SVG chart).
"""

from __future__ import annotations

import html


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def _fmt_usd(value, digits=2):
    if value is None:
        return "n/a"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if abs(value) < 1:
        return f"${value:,.6f}"
    return f"${value:,.{digits}f}"


def _fmt_pct(value):
    if value is None:
        return "n/a"
    try:
        return f"{float(value):+.2f}%"
    except (TypeError, ValueError):
        return "n/a"


def svg_price_chart(series, width=720, height=220):
    """Line chart as inline SVG from [[timestamp_ms, price], ...] points."""
    points = []
    for p in series or []:
        try:
            points.append((float(p[0]), float(p[1])))
        except (TypeError, ValueError, IndexError):
            continue
    if len(points) < 2:
        return "<p class='muted'>No chart series available for this token.</p>"
    values = [v for _, v in points]
    lo, hi = min(values), max(values)
    pad = (hi - lo) * 0.08 or (hi * 0.05 if hi else 1.0)
    lo -= pad
    hi += pad
    left, right, top, bottom = 8, width - 8, 14, height - 22
    coords = []
    for i, (_, v) in enumerate(points):
        x = left + (right - left) * (i / (len(points) - 1))
        y = top + (bottom - top) * (1 - (v - lo) / (hi - lo))
        coords.append(f"{x:.1f},{y:.1f}")
    first_v, last_v = values[0], values[-1]
    return (
        f"<svg viewBox='0 0 {width} {height}' role='img' aria-label='price chart' "
        f"style='width:100%;height:auto;display:block'>"
        f"<line x1='{left}' y1='{bottom}' x2='{right}' y2='{bottom}' stroke='#334155' stroke-width='1'/>"
        f"<polyline fill='none' stroke='#38bdf8' stroke-width='2' points='{' '.join(coords)}'/>"
        f"<text x='{left}' y='11' fill='#94a3b8' font-size='11'>high {_fmt_usd(hi)}</text>"
        f"<text x='{left}' y='{height - 6}' fill='#94a3b8' font-size='11'>low {_fmt_usd(lo)}</text>"
        f"<text x='{right}' y='11' fill='#94a3b8' font-size='11' text-anchor='end'>"
        f"start {_fmt_usd(first_v)} → end {_fmt_usd(last_v)}</text>"
        f"</svg>"
    )


def _pill(text, css_class):
    return f"<span class='pill {css_class}'>{esc(text)}</span>"


def render_dashboard(report):
    snap = report.get("snapshot", {}) or {}
    mint = report.get("mint") or {}
    chart = report.get("chart", {}) or {}
    name = snap.get("name") or report.get("query", "token")
    symbol = snap.get("symbol") or ""
    title = name if not symbol else f"{name} ({symbol})"
    band = report.get("band") or "n/a"
    band_class = {"Low": "low", "Medium": "med", "High": "high"}.get(band, "med")
    score = report.get("score")

    flags_html = "".join(
        f"<li class='flag {esc(f.get('level'))}'><b>{esc(str(f.get('title', '')).upper())}</b>"
        f" <span class='muted'>[{esc(f.get('level'))}]</span><br>{esc(f.get('detail'))}</li>"
        for f in report.get("flags", [])
    ) or "<li class='muted'>No flags.</li>"

    narrative_html = "".join(f"<li>{esc(s)}</li>" for s in report.get("narrative", []))

    pools = report.get("pools") or []
    if pools:
        rows = "".join(
            "<tr>"
            f"<td>{esc(p.get('name'))}</td><td>{esc(p.get('dex'))}</td>"
            f"<td class='num'>{_fmt_usd(p.get('reserve_usd'), 0)}</td>"
            f"<td class='num'>{_fmt_usd(p.get('volume24h_usd'), 0)}</td>"
            f"<td class='num'>{_fmt_usd(p.get('price_usd')) if p.get('is_base') else '— (token is quote side)'}</td>"
            "</tr>"
            for p in pools
        )
        pools_html = (
            f"<p class='muted'>Source: {esc(report.get('pools_source'))} · "
            f"Total reserves across pools shown: <b>{_fmt_usd(report.get('total_pool_reserve_usd'), 0)}</b></p>"
            "<table><thead><tr><th>Pool</th><th>DEX</th><th>Reserve (USD)</th>"
            f"<th>24h volume (USD)</th><th>Token price in pool</th></tr></thead><tbody>{rows}</tbody></table>"
        )
    else:
        pools_html = "<p class='muted'>No pool data available for this token from currently configured sources.</p>"

    comps = report.get("comparables") or []
    comps_html = ""
    if comps:
        items = "".join(
            f"<li>{esc(c.get('name'))} ({esc(c.get('symbol'))}): <b>{_fmt_pct(c.get('change_24h_pct'))}</b></li>"
            for c in comps
        )
        comps_html = f"<section class='card'><h2>Same-category comparables (24h)</h2><ul>{items}</ul></section>"

    if mint.get("exists"):
        mint_rows = "".join(
            f"<tr><td>{esc(label)}</td><td>{esc(value)}</td></tr>"
            for label, value in [
                ("Supply (uiAmount)", mint.get("ui_supply")),
                ("Decimals", mint.get("decimals")),
                ("Mint authority", mint.get("mint_authority") or "none (revoked)"),
                ("Freeze authority", mint.get("freeze_authority") or "none (revoked)"),
                ("Program", mint.get("owner_program")),
            ]
        )
        mint_html = f"<table><tbody>{mint_rows}</tbody></table>"
        if mint.get("note"):
            mint_html += f"<p class='muted'>{esc(mint['note'])}</p>"
    elif mint:
        mint_html = f"<p class='muted'>{esc(mint.get('note') or 'No mint data returned.')}</p>"
    else:
        mint_html = "<p class='muted'>No Solana mint resolved for this asset.</p>"
    if report.get("onchain_note"):
        mint_html += f"<p class='muted'>{esc(report['onchain_note'])}</p>"

    # --- Deep checks card (Token-2022, concentration, creator, metadata) ---
    deep_parts = []
    exts = mint.get("extensions") or []
    if mint.get("token_program"):
        deep_parts.append(f"<p>Token program: <code>{esc(mint.get('token_program'))}</code></p>")
    if exts:
        items = "".join(
            f"<li><b>{esc(e.get('name'))}</b>: {esc(', '.join(f'{k}={v}' for k, v in list((e.get('state') or {}).items())[:3]) or 'enabled')}</li>"
            for e in exts
        )
        deep_parts.append(f"<p><b>Token-2022 extensions</b></p><ul>{items}</ul>")
    conc = report.get("concentration") or {}
    if conc:
        supply_ui = mint.get("ui_supply") or 0
        rows = ""
        for rank, acct in enumerate(report.get("largest_accounts") or [], 1):
            share = (acct.get("ui_amount") or 0) / supply_ui * 100 if supply_ui else 0
            rows += (f"<tr><td>#{rank}</td><td><code>{esc(acct.get('address'))}</code></td>"
                     f"<td class='num'>{esc(acct.get('ui_amount'))}</td><td class='num'>{share:.2f}%</td></tr>")
        deep_parts.append(
            f"<p><b>Holder concentration (token accounts)</b> — top1 {esc(conc.get('top1_pct'))}% · "
            f"top5 {esc(conc.get('top5_pct'))}% · top10 {esc(conc.get('top10_pct'))}% · top20 {esc(conc.get('top20_pct'))}%"
            " <span class='muted'>(accounts incl. pool vaults/CEX wallets, not unique holders)</span></p>"
            f"<table><thead><tr><th>#</th><th>Token account</th><th>UI amount</th><th>Share</th></tr></thead><tbody>{rows}</tbody></table>"
        )
    creator = report.get("creator") or {}
    if creator:
        if creator.get("known"):
            deep_parts.append(
                f"<p><b>Creator fingerprint</b> — minted by <code>{esc(creator.get('deployer'))}</code> "
                f"({esc(creator.get('deployer_tx_count_observed'))} signer txs observed"
                f"{' (capped)' if creator.get('capped') else ''})</p>"
            )
        else:
            deep_parts.append(f"<p><b>Creator fingerprint</b> <span class='muted'>unknown — {esc(creator.get('note'))}</span></p>")
    metadata = report.get("metadata") or {}
    if metadata:
        if metadata.get("exists"):
            deep_parts.append(
                f"<p><b>Metaplex metadata</b> — PDA <code>{esc(metadata.get('pda'))}</code>, "
                f"mutable: <b>{esc(metadata.get('is_mutable'))}</b>, update authority "
                f"<code>{esc(metadata.get('update_authority'))}</code></p>"
            )
        else:
            deep_parts.append("<p><b>Metaplex metadata</b> <span class='muted'>no metadata PDA found for this mint</span></p>")
    for label, detail in (report.get("authority_details") or {}).items():
        deep_parts.append(f"<p><b>{esc(label)} authority</b> is an SPL multisig: {esc(detail.get('m'))}-of-{esc(detail.get('n'))} signers</p>")
    deep_html = (
        f"<section class='card'><h2>Deep checks — extensions, concentration, creator, metadata</h2>{''.join(deep_parts)}</section>"
        if deep_parts else ""
    )

    sources_html = "".join(f"<li>{esc(s)}</li>" for s in dict.fromkeys(report.get("sources", [])))
    notes_html = "".join(f"<li>{esc(n)}</li>" for n in report.get("notes", []))
    days = report.get("days", 7)

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} — Token due-diligence</title>
<style>
body{{margin:0;font-family:system-ui,Segoe UI,Roboto,sans-serif;background:#0b1220;color:#e2e8f0}}
main{{max-width:1080px;margin:0 auto;padding:24px}}
h1{{font-size:28px;margin:0 0 4px}} h2{{font-size:17px;margin:0 0 10px}}
.muted{{color:#94a3b8;font-size:13px}} .num{{text-align:right;font-variant-numeric:tabular-nums}}
.card{{background:#111a2e;border:1px solid #1e293b;border-radius:12px;padding:16px;margin:14px 0}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}}
.kpi{{background:#111a2e;border:1px solid #1e293b;border-radius:12px;padding:14px}}
.kpi .v{{font-size:20px;font-weight:700;margin-top:4px}}
.pill{{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:700}}
.pill.low{{background:#14532d;color:#86efac}} .pill.med{{background:#713f12;color:#fde68a}} .pill.high{{background:#7f1d1d;color:#fecaca}}
.score{{font-size:40px;font-weight:800}}
table{{border-collapse:collapse;width:100%;font-size:14px}} th,td{{padding:6px 8px;border-bottom:1px solid #1e293b;text-align:left}}
.flag{{margin:8px 0;padding-left:10px}} .flag.high{{border-left:4px solid #ef4444}} .flag.medium{{border-left:4px solid #f59e0b}} .flag.low{{border-left:4px solid #38bdf8}} .flag.info{{border-left:4px solid #475569}}
.two{{display:grid;grid-template-columns:1fr 1fr;gap:14px}} @media(max-width:820px){{.two{{grid-template-columns:1fr}}}}
input,select{{padding:8px;border-radius:8px;border:1px solid #334155;background:#0f172a;color:#e2e8f0}}
button{{padding:8px 14px;border-radius:8px;border:0;background:#0284c7;color:#fff;font-weight:700;cursor:pointer}}
a{{color:#38bdf8}} ul{{margin:6px 0}}
</style></head><body><main>
<header>
<h1>{esc(title)}</h1>
<p class="muted">Solana token due-diligence · query <code>{esc(report.get('query'))}</code> · last {esc(days)} day(s) · CoinGecko API + Solana RPC</p>
<form method="GET" action="/report">
<label>Token (CoinGecko id, ticker, or Solana mint)
<input name="q" value="{esc(report.get('query'))}" size="42" required></label>
<label>Days <select name="days">{''.join(f"<option {'selected' if str(days)==d else ''} value='{d}'>{d}</option>" for d in ('1','7','14','30'))}</select></label>
<button type="submit">Run due diligence</button>
</form>
<p class="muted">Try: <a href="/report?q=jupiter-exchange-solana&amp;days=7">Jupiter (JUP)</a> ·
<a href="/report?q=solana&amp;days=7">Solana (SOL)</a> ·
<a href="/report?q=JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN&amp;days=7">JUP by mint address</a></p>
</header>

<section class="grid">
<div class="kpi">Price (USD)<div class="v">{_fmt_usd(snap.get('price_usd'))}</div></div>
<div class="kpi">Market cap<div class="v">{_fmt_usd(snap.get('market_cap_usd'), 0)}</div></div>
<div class="kpi">24h change<div class="v">{_fmt_pct(snap.get('change_24h_pct'))}</div></div>
<div class="kpi">Chart-window change<div class="v">{_fmt_pct(chart.get('change_pct'))}</div></div>
<div class="kpi">Risk score<div class="v"><span class="score">{esc(score if score is not None else 'n/a')}</span>/100 {_pill(band, band_class)}</div></div>
</section>

<section class="card"><h2>Price — last {esc(days)} day(s) (CoinGecko market_chart)</h2>{svg_price_chart(chart.get('series'))}</section>

<section class="card"><h2>What's happening (grounded summary)</h2><ul>{narrative_html or "<li class='muted'>No narrative available.</li>"}</ul></section>

<section class="card"><h2>Risk flags</h2><ul>{flags_html}</ul>
<p class="muted">Heuristic: high=25, medium=10, low=3, info=0 (cap 100). Every point is explained by a flag above.</p></section>

<div class="two">
<section class="card"><h2>Solana mint checks</h2>{mint_html}</section>
<section class="card"><h2>Top DEX pools &amp; liquidity</h2>{pools_html}</section>
</div>

{deep_html}
{comps_html}

<section class="card"><h2>Sources &amp; notes</h2><ul>{sources_html}</ul>
{("<ul>" + notes_html + "</ul>") if notes_html else ""}
<p>Market data via <a href="https://www.coingecko.com/en/api">CoinGecko API</a>.
Solana checks via public JSON-RPC. Research tool only — not financial advice.</p></section>
</main></body></html>"""
