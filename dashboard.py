"""HTML dashboard rendering for a diligence report.

Pure functions (report dict -> HTML string) so the same renderer powers
the live server (app.py), static HTML exports (--html-out), and tests.
All report-derived strings are HTML-escaped; the page uses no external
assets (inline CSS, server-generated inline SVG chart/gauge/sparkline).
"""

from __future__ import annotations

import html
import math
import os
import urllib.parse
from datetime import datetime, timezone

from diligence import SOL_MINT, USDC_MINT, USDT_MINT


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def _fmt_usd(value, digits=2):
    if value is None:
        return "n/a"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if abs(value) < 0.01:
        return "$" + f"{value:,.10f}".rstrip("0").rstrip(".")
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


def _series_points(series):
    points = []
    for p in series or []:
        try:
            points.append((float(p[0]), float(p[1])))
        except (TypeError, ValueError, IndexError):
            continue
    return points


def svg_price_chart(series, width=880, height=260):
    """Area+line chart as inline SVG from [[timestamp_ms, price], ...]."""
    points = _series_points(series)
    if len(points) < 2:
        return "<p class='muted'>No chart series available for this token.</p>"
    values = [v for _, v in points]
    lo, hi = min(values), max(values)
    pad = (hi - lo) * 0.10 or (hi * 0.05 if hi else 1.0)
    lo -= pad
    hi += pad
    left, right, top, bottom = 10, width - 10, 18, height - 26
    coords = []
    for i, (_, v) in enumerate(points):
        x = left + (right - left) * (i / (len(points) - 1))
        y = top + (bottom - top) * (1 - (v - lo) / (hi - lo))
        coords.append((x, y))
    polyline = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    area = polyline + f" {right},{bottom} {left},{bottom}"
    grid = ""
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        gy = top + (bottom - top) * frac
        grid += f"<line x1='{left}' y1='{gy:.1f}' x2='{right}' y2='{gy:.1f}' stroke='#1e293b' stroke-width='1' stroke-dasharray='3 5'/>"
    first_v, last_v = values[0], values[-1]
    dates_html = "".join(
        f"<text x='{tx}' y='{height - 4}' fill='#64748b' font-size='10' text-anchor='{anchor}'>"
        f"{datetime.fromtimestamp(points[idx][0] / 1000, tz=timezone.utc).strftime('%b %d')}</text>"
        for idx, tx, anchor in ((0, left, "start"), (len(points) // 2, width / 2, "middle"),
                                (len(points) - 1, right, "end"))
    )
    return (
        f"<svg viewBox='0 0 {width} {height}' role='img' aria-label='Price chart, start {_fmt_usd(first_v)} to end {_fmt_usd(last_v)}' class='chart'>"
        "<defs><linearGradient id='priceFill' x1='0' y1='0' x2='0' y2='1'>"
        "<stop offset='0%' stop-color='#e11d48' stop-opacity='0.38'/>"
        "<stop offset='100%' stop-color='#e11d48' stop-opacity='0.02'/></linearGradient></defs>"
        f"{grid}"
        f"<polygon fill='url(#priceFill)' points='{area}'/>"
        f"<polyline fill='none' stroke='#e11d48' stroke-width='2.5' stroke-linejoin='round' stroke-linecap='round' points='{polyline}'/>"
        f"<circle cx='{coords[-1][0]:.1f}' cy='{coords[-1][1]:.1f}' r='4.5' fill='#e11d48'/>"
        f"<text x='{left}' y='12' fill='#94a3b8' font-size='11'>high {_fmt_usd(hi)}</text>"
        f"<text x='{left}' y='{height - 18}' fill='#94a3b8' font-size='11'>low {_fmt_usd(lo)}</text>"
        f"{dates_html}"
        f"<text x='{right}' y='12' fill='#94a3b8' font-size='11' text-anchor='end'>"
        f"start {_fmt_usd(first_v)} → end {_fmt_usd(last_v)}</text>"
        f"</svg>"
    )


def svg_sparkline(series, width=170, height=42):
    points = _series_points(series)
    if len(points) < 2:
        return ""
    values = [v for _, v in points]
    lo, hi = min(values), max(values)
    span = (hi - lo) or (hi or 1.0)
    coords = []
    for i, (_, v) in enumerate(points):
        x = 2 + (width - 4) * (i / (len(points) - 1))
        y = 3 + (height - 6) * (1 - (v - lo) / span)
        coords.append(f"{x:.1f},{y:.1f}")
    color = "#4ade80" if values[-1] >= values[0] else "#f87171"
    return (
        f"<svg viewBox='0 0 {width} {height}' class='spark' aria-hidden='true'>"
        f"<polyline fill='none' stroke='{color}' stroke-width='2' stroke-linejoin='round' points='{' '.join(coords)}'/></svg>"
    )


def svg_risk_gauge(score, band):
    numeric = isinstance(score, (int, float))
    pct = max(0.0, min(100.0, float(score))) if numeric else 0.0
    radius = 52
    circumference = 2 * math.pi * radius
    dash = pct / 100 * circumference
    display = str(int(score)) if numeric else "n/a"
    return (
        f"<svg viewBox='0 0 140 140' class='gauge' role='img' aria-label='Risk score {esc(display)} out of 100, {esc(band or 'n/a')}'>"
        "<defs><linearGradient id='riskGrad' x1='0' y1='0' x2='1' y2='0'>"
        "<stop offset='0%' stop-color='#4ade80'/><stop offset='55%' stop-color='#fbbf24'/>"
        "<stop offset='100%' stop-color='#f87171'/></linearGradient></defs>"
        f"<circle cx='70' cy='70' r='{radius}' fill='none' stroke='#1e293b' stroke-width='11'/>"
        f"<circle cx='70' cy='70' r='{radius}' fill='none' stroke='url(#riskGrad)' stroke-width='11' "
        f"stroke-linecap='round' stroke-dasharray='{dash:.1f} {circumference:.1f}' transform='rotate(-90 70 70)'/>"
        f"<text x='70' y='72' text-anchor='middle' fill='#f8fafc' font-size='34' font-weight='800' class='gauge-score'>{esc(display)}</text>"
        "<text x='70' y='92' text-anchor='middle' fill='#94a3b8' font-size='11'>/ 100</text>"
        f"<text x='70' y='112' text-anchor='middle' fill='#cbd5e1' font-size='12' font-weight='700'>{esc(band or 'n/a')}</text>"
        "</svg>"
    )


def _fmt_val(v):
    if v is None:
        return "none"
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (list, dict)):
        return f"[{len(v)} items]" if v else "none"
    s = str(v)
    return s if len(s) <= 44 else s[:41] + "…"


def _pill(text, css_class):
    return f"<span class='pill {css_class}'>{esc(text)}</span>"


CSS = """
*{box-sizing:border-box} ::selection{background:#e11d48;color:#fff}
html{scroll-behavior:smooth}
body{overflow-x:hidden}
body{margin:0;font-family:Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:#f3ecec;
background:radial-gradient(900px 520px at 12% -5%,rgba(225,29,72,.22),transparent 60%),
radial-gradient(820px 520px at 92% 0%,rgba(153,27,27,.16),transparent 55%),
radial-gradient(700px 600px at 50% 115%,rgba(225,29,72,.10),transparent 60%),#050304}
main{max-width:1120px;margin:0 auto;padding:20px 22px 40px}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap;padding:6px 0 16px}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;letter-spacing:.14em;font-size:13px}
.brand .mark{width:26px;height:26px;border-radius:8px;background:linear-gradient(135deg,#e11d48,#fb7185);display:grid;place-items:center;color:#14100c;font-weight:900}
.brand .grad{background:linear-gradient(90deg,#e11d48,#fb7185);-webkit-background-clip:text;background-clip:text;color:transparent}
.search-form{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
input,select{padding:9px 12px;border-radius:999px;border:1px solid rgba(255,255,255,.12);background:rgba(255,255,255,.05);color:#e6e9f0;outline:none}
input:focus,select:focus{border-color:#e11d48}
button{padding:9px 16px;border-radius:999px;border:0;background:linear-gradient(135deg,#e11d48,#fb7185);color:#171310;font-weight:800;cursor:pointer}
button:hover{filter:brightness(1.08)}
.card{background:linear-gradient(145deg,rgba(255,255,255,.075),rgba(255,255,255,.018) 55%,rgba(225,29,72,.05));
border:1px solid rgba(255,255,255,.10);border-radius:18px;padding:18px;margin:14px 0;position:relative;
backdrop-filter:blur(10px);box-shadow:inset 0 1px 0 rgba(255,255,255,.10),inset 0 -1px 0 rgba(0,0,0,.4),0 14px 36px rgba(0,0,0,.5);
animation:fadeUp .65s cubic-bezier(.16,1,.3,1) both}
.card::before{content:"";position:absolute;inset:0;border-radius:18px;pointer-events:none;
background:linear-gradient(180deg,rgba(255,255,255,.09),transparent 38%)}
.card:hover{border-color:rgba(255,255,255,.14)}
h1{font-size:32px;margin:0;line-height:1.1} h2{font-size:16px;margin:0 0 12px;letter-spacing:.02em;text-transform:uppercase;color:#f1f5f9}
.muted{color:#8b95a7;font-size:13px} .num{text-align:right;font-variant-numeric:tabular-nums}
.hero{display:grid;grid-template-columns:1fr auto;gap:20px;align-items:center}
.hero-head{display:flex;gap:16px;align-items:center}
.token-logo,.avatar{width:64px;height:64px;border-radius:50%;flex:0 0 auto}
.token-logo{border:2px solid rgba(255,255,255,.15);background:#0f172a}
.avatar{display:grid;place-items:center;background:linear-gradient(135deg,#e11d48,#fb7185);color:#171310;font-size:28px;font-weight:900}
.price-big{font-size:38px;font-weight:850;margin:8px 0 2px}
.pill{display:inline-block;padding:3px 11px;border-radius:999px;font-size:12px;font-weight:750}
.pill.low{background:rgba(74,222,128,.14);color:#4ade80}.pill.med{background:rgba(251,191,36,.14);color:#fbbf24}.pill.high{background:rgba(248,113,113,.14);color:#f87171}
.pill.up{background:rgba(74,222,128,.13);color:#4ade80}.pill.down{background:rgba(248,113,113,.13);color:#f87171}
.meta-row{display:flex;gap:18px;flex-wrap:wrap;margin-top:12px}
.meta-row .lbl{font-size:10.5px;letter-spacing:.12em;text-transform:uppercase;color:#8b95a7}
.meta-row .val{font-weight:700;margin-top:2px}
.gauge{width:168px;height:168px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.kpi{background:rgba(255,255,255,.035);border:1px solid rgba(255,255,255,.08);border-radius:16px;padding:15px}
.kpi .lbl{font-size:10.5px;letter-spacing:.12em;text-transform:uppercase;color:#8b95a7}
.kpi .v{font-size:21px;font-weight:800;margin-top:5px}
.kpi .sub{font-size:12px;color:#8b95a7;margin-top:3px}.spark{margin-top:8px;width:100%}
.chart{width:100%;height:auto;display:block}
ul{margin:6px 0;padding-left:2px;list-style:none}
.narrative li{padding:7px 0 7px 20px;position:relative;line-height:1.5}
.narrative li::before{content:"";position:absolute;left:2px;top:15px;width:8px;height:8px;border-radius:3px;background:linear-gradient(135deg,#e11d48,#fb7185)}
.flag{display:flex;gap:10px;align-items:flex-start;padding:10px 12px;margin:8px 0;border-radius:12px;background:rgba(255,255,255,.03);border:1px solid rgba(255,255,255,.06)}
.flag.high{border-left:4px solid #f87171}.flag.medium{border-left:4px solid #fbbf24}.flag.low{border-left:4px solid #38bdf8}.flag.info{border-left:4px solid #475569}
.sev{font-size:10px;font-weight:850;letter-spacing:.1em;text-transform:uppercase;padding:3px 8px;border-radius:999px;flex:0 0 auto;margin-top:1px}
.sev.high{background:rgba(248,113,113,.16);color:#f87171}.sev.medium{background:rgba(251,191,36,.16);color:#fbbf24}.sev.low{background:rgba(56,189,248,.16);color:#38bdf8}.sev.info{background:rgba(148,163,184,.16);color:#94a3b8}
table{border-collapse:collapse;width:100%;font-size:13.5px} th{color:#8b95a7;font-weight:650;font-size:11px;letter-spacing:.08em;text-transform:uppercase;text-align:left}
th,td{padding:7px 8px;border-bottom:1px solid rgba(255,255,255,.06)}
tbody tr:hover{background:rgba(255,255,255,.03)}
.two{display:grid;grid-template-columns:1fr 1fr;gap:14px}@media(max-width:860px){.two{grid-template-columns:1fr}.hero{grid-template-columns:1fr}}
.chips{display:flex;gap:8px;flex-wrap:wrap}
.chip{padding:7px 12px;border-radius:999px;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.08);font-size:13px}
code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px;color:#fbbf24;word-break:break-all}
a{color:#7dd3fc} .deep h3{font-size:13px;margin:14px 0 6px;color:#f1f5f9;text-transform:uppercase;letter-spacing:.06em}
.scroll-x{overflow-x:auto}
.kpi{background:linear-gradient(145deg,rgba(255,255,255,.07),rgba(255,255,255,.015) 60%);border:1px solid rgba(255,255,255,.10);
box-shadow:inset 0 1px 0 rgba(255,255,255,.09),0 10px 26px rgba(0,0,0,.45);animation:fadeUp .6s cubic-bezier(.16,1,.3,1) both}
.grid .kpi:nth-child(2){animation-delay:.07s}.grid .kpi:nth-child(3){animation-delay:.14s}.grid .kpi:nth-child(4){animation-delay:.21s}
main>section.card:nth-of-type(3){animation-delay:.08s}main>section.card:nth-of-type(4){animation-delay:.16s}
main>section.card:nth-of-type(5){animation-delay:.24s}main>section.card:nth-of-type(6){animation-delay:.32s}
main>section.card:nth-of-type(7){animation-delay:.4s}main>section.card:nth-of-type(8){animation-delay:.48s}
@keyframes fadeUp{from{transform:translateY(16px)}to{transform:none}}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes shimmer{to{background-position:-200% 0}}
@keyframes pulseSoft{0%,100%{opacity:1}50%{opacity:.55}}
.chart{animation:fadeUp .8s .25s cubic-bezier(.16,1,.3,1) both}
.gauge{animation:fadeUp .7s .15s cubic-bezier(.16,1,.3,1) both}
button{box-shadow:inset 0 1px 0 rgba(255,255,255,.45),0 6px 20px rgba(225,29,72,.40);transition:filter .15s,transform .15s}
button:hover{transform:translateY(-1px)} button:disabled{opacity:.65;transform:none}
.checking{position:fixed;inset:0;z-index:60;display:grid;place-items:center;background:rgba(4,2,3,.74);backdrop-filter:blur(7px)}
.checking[hidden]{display:none!important}
.beginner{margin-top:10px;padding:10px 12px;border-radius:12px;background:rgba(225,29,72,.10);border:1px solid rgba(225,29,72,.35);font-size:14px}
.flag-explain{margin-top:5px;color:#a8a0a0;font-size:13px}.flag-explain summary{cursor:pointer;color:#7dd3fc}
.layout{display:grid;grid-template-columns:248px minmax(0,1fr);gap:16px;align-items:start}
.sidebar{position:sticky;top:84px;display:flex;flex-direction:column;gap:12px}
.side-card{background:linear-gradient(145deg,rgba(255,255,255,.06),rgba(255,255,255,.015));border:1px solid rgba(255,255,255,.09);border-radius:16px;padding:14px;box-shadow:inset 0 1px 0 rgba(255,255,255,.07)}
.side-card h2{font-size:12px;letter-spacing:.12em;text-transform:uppercase;color:#fda4af;margin:0 0 10px}
.side-card h3{font-size:12px;letter-spacing:.1em;text-transform:uppercase;color:#e5e7eb;margin:0 0 8px}
.side-nav{display:flex;flex-direction:column;gap:6px;margin-bottom:4px}
.side-nav a{padding:8px 10px;border-radius:10px;background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.06);color:#e6e9f0;text-decoration:none;font-size:13.5px}
.side-nav a:hover{border-color:rgba(225,29,72,.55)}
.side-form{display:flex;flex-direction:column;gap:6px;margin-top:12px}
.side-form label{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#8b95a7}
.side-form input{width:100%}.side-form button{width:100%}
.side-row{display:flex;justify-content:space-between;gap:8px;font-size:13px;padding:4px 0;color:#cbd5e1}
.side-row b{color:#f8fafc}
.content{min-width:0}.content>*:first-child{margin-top:0}
@media(max-width:900px){.layout{grid-template-columns:1fr}.sidebar{position:static}}
.more-tools{color:#a8a0a0;font-size:13px}.more-tools summary{cursor:pointer;padding:6px 0}
.sample-banner{margin:0 0 14px;padding:12px 16px;border-radius:14px;border:1px solid rgba(225,29,72,.55);
background:linear-gradient(145deg,rgba(225,29,72,.22),rgba(225,29,72,.06));font-weight:700;font-size:14px}
.hero>*{min-width:0}.kpi .v{overflow-wrap:anywhere}.sample-banner,.flag>div,.hero-head{min-width:0;overflow-wrap:anywhere}
@media (max-width:560px){.kpi .v{font-size:17px}.hero-head .muted{overflow-wrap:anywhere}}
.checking-card{text-align:center;padding:28px 34px;border-radius:20px;border:1px solid rgba(255,255,255,.12);
background:linear-gradient(145deg,rgba(255,255,255,.09),rgba(255,255,255,.02));box-shadow:inset 0 1px 0 rgba(255,255,255,.12),0 24px 60px rgba(0,0,0,.6);
animation:fadeUp .35s cubic-bezier(.16,1,.3,1) both;max-width:88vw}
.spinner{width:56px;height:56px;margin:0 auto 16px;border-radius:50%;border:3px solid rgba(255,255,255,.12);
border-top-color:#e11d48;border-right-color:#fb7185;animation:spin .75s linear infinite}
.checking-title{font-size:19px;font-weight:800;animation:pulseSoft 1.6s ease-in-out infinite}
.checking-sub{color:#a8a0a0;font-size:13px;margin-top:5px}
.skeleton{margin-top:18px}
.skeleton span{display:block;height:10px;border-radius:6px;margin:9px auto;
background:linear-gradient(90deg,rgba(255,255,255,.05),rgba(225,29,72,.22),rgba(255,255,255,.05));background-size:200% 100%;animation:shimmer 1.15s linear infinite}
.skeleton span:nth-child(1){width:210px}.skeleton span:nth-child(2){width:160px}.skeleton span:nth-child(3){width:110px}
button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid #e11d48;outline-offset:2px}
@media (max-width:560px){
  h1{font-size:24px}.price-big{font-size:30px}
  .search-form{flex-direction:column;align-items:stretch;width:100%}
  .search-form input,.search-form select,.search-form button{width:100%}
  .hero-head{flex-wrap:wrap}.meta-row{gap:12px}.meta-row>div{min-width:0}
  .topbar{flex-direction:column;align-items:flex-start}
}
/* Professional polish layer */
body{-webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-thumb{background:#3f1218;border-radius:8px;border:2px solid #050304}
::-webkit-scrollbar-track{background:transparent}
h1{letter-spacing:-.02em}.price-big{letter-spacing:-.02em;font-weight:800}
.card{border-radius:16px;padding:22px;box-shadow:inset 0 1px 0 rgba(255,255,255,.06),0 10px 28px rgba(0,0,0,.38)}
.kpi{border-radius:14px;padding:16px}
.topbar{border-bottom:1px solid rgba(255,255,255,.07);padding-bottom:14px}
.topbar form{flex:0 1 auto}.topbar form input{min-width:0}
th{border-bottom:1px solid rgba(255,255,255,.12)}
@media (prefers-reduced-motion: reduce){*{animation:none!important;transition:none!important}}
"""


def sample_report():
    """Deterministic offline SAMPLE report (demo mode: no live API calls).

    Lets judges evaluate the full UX instantly even when public APIs are
    rate-limited. Every section is labelled SAMPLE — never mixed with live data.
    """
    return {
        "query": "jupiter-exchange-solana",
        "days": 7,
        "coin_id": "jupiter-exchange-solana",
        "snapshot": {
            "name": "Jupiter (SAMPLE)", "symbol": "JUP", "coingecko_id": "jupiter-exchange-solana",
            "categories": ["Decentralized Exchange (DEX)", "Solana Ecosystem"],
            "solana_mint": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN",
            "price_usd": 0.202, "market_cap_usd": 671_000_000, "rank": 81,
            "ath_usd": 2.0, "ath_date": "2024-01-31T07:02:47.000Z",
            "change_24h_pct": -0.4, "change_7d_pct": -4.0,
            "volume_24h_usd": 38_000_000, "circulating_supply": 3_300_000_000,
            "total_supply": 7_000_000_000, "fdv_usd": 1_414_000_000, "max_supply": None,
            "homepage": "https://jup.ag", "twitter": "JupiterExchange", "github": None,
            "dev_commits_last_4_weeks": 57, "genesis_date": "2024-01-31", "image_url": None,
        },
        "chart": {"points": 48, "first_usd": 0.213, "last_usd": 0.202, "change_pct": -5.2,
                  "high_usd": 0.214, "low_usd": 0.187, "range_pct": 12.9, "daily_return_stdev_pct": 0.88,
                  "series": [[1734000000000 + i * 12868085,
                              round(0.213 + 0.012 * math.sin(i / 3.1) - 0.011 * i / 47, 6)]
                             for i in range(48)]},
        "mint": {"exists": True, "owner_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                 "token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "extensions": [],
                 "supply_raw": "6861485325994757", "decimals": 6, "ui_supply": 6861485325.99,
                 "mint_authority": None, "freeze_authority": None},
        "largest_accounts": [
            {"address": "AcctWallet11111111111111111111111111111", "ui_amount": 120_000_000.0, "classification": "wallet"},
            {"address": "AcctVault22222222222222222222222222222", "ui_amount": 90_000_000.0, "classification": "program_vault"},
        ],
        "concentration": {"top1_pct": 1.75, "top5_pct": 6.1, "top10_pct": 9.8, "top20_pct": 14.2,
                          "accounts_examined": 20, "wallet_top10_pct": 3.4, "wallet_top20_pct": 5.1},
        "concentration_source": "SAMPLE fixture",
        "creator": {"known": True, "deployer": "DeployerSample1111111111111111111111",
                    "creation_block_time": 1706736000, "creation_signature": "SAMPLE",
                    "deployer_tx_count_observed": 42, "deployer_first_seen": 1700000000, "capped": False},
        "metadata": {"exists": True, "pda": "5pddDLA4taryBwRYGdtKmS9qkwssXD8vHECeNbCZnwUy",
                     "is_mutable": True, "update_authority": "61aq585V8cR2sZBeawJFt2NPqmN7zDi1sws4KLs5xHXV",
                     "name": "Jupiter", "symbol": "JUP"},
        "authority_details": {},
        "gt_info": {"gt_score": 82.0, "is_honeypot": False, "developer_holding_percentage": 4.2, "holders": 123456},
        "exit_slippage": {"status": "ok", "amount_usd": 1000, "out_amount": "5120000000",
                          "price_impact_pct": 0.42, "gap_pct": 0.61, "route_steps": 3},
        "pools": [
            {"name": "JUP / SOL", "dex": "meteora", "reserve_usd": 1_377_736.0, "volume24h_usd": 648_892.0,
             "price_usd": 0.2015, "is_base": True, "created_at": "2024-03-19T03:11:43Z",
             "address": "SamplePool1111111111111111111111111111111",
             "fdv_usd": 1381226010.0, "txns_h24": {"buys": 543, "sells": 410}},
            {"name": "JUP / SOL", "dex": "orca", "reserve_usd": 414_937.0, "volume24h_usd": 475_671.0,
             "price_usd": 0.2024, "is_base": True, "created_at": "2024-03-19T03:11:43Z",
             "address": "SamplePool22222222222222222222222222222",
             "fdv_usd": 1381226010.0, "txns_h24": {"buys": 310, "sells": 288}},
        ],
        "pools_source": "SAMPLE fixture",
        "total_pool_reserve_usd": 1_792_673.0,
        "comparables": [{"name": "BNB", "symbol": "BNB", "change_24h_pct": -0.55},
                        {"name": "Uniswap", "symbol": "UNI", "change_24h_pct": 1.93}],
        "onchain_note": None,
        "narrative": [
            "Jupiter is underperforming its CoinGecko category average over 24h (-0.40% vs +0.39% average across 2 comparables).",
            "Over the 7-day chart window it changed -5.20% with an intra-window range of 12.9% of the starting price.",
            "On Solana, neither mint nor freeze authority is set on this mint.",
            "No cause for any move is asserted here — these figures describe what the data shows, with sources listed below.",
        ],
        "flags": [
            {"level": "medium", "title": "Token metadata is mutable", "detail": "Update authority can change name/symbol/URI after launch. (SAMPLE)"},
            {"level": "low", "title": "90% below all-time high", "detail": "ATH $2.0000 vs now $0.2020. (SAMPLE)"},
            {"level": "info", "title": "Mint/freeze authorities revoked", "detail": "Neither mint nor freeze authority is set on the Solana mint. (SAMPLE)"},
            {"level": "low", "title": "Circulating < total supply", "detail": "Locked/unreleased supply remains; check unlock schedule. (SAMPLE)"},
            {"level": "info", "title": "Supply figures disagree by 108%", "detail": "CoinGecko circulating vs Solana uiAmount supply (locked/vesting accounting differs). (SAMPLE)"},
        ],
        "score": 16, "band": "Low",
        "notes": ["SAMPLE fixture report — deterministic offline demo data. No live APIs were called."],
        "sources": ["SAMPLE fixture (offline demo mode)"],
        "data_completeness": {"sections_present": 6, "sections_total": 6, "missing": []},
        "score_confidence": "High",
        "wallet_clusters": {"clusters": [{"funder": "FunderSample111", "wallets": ["W1", "W2"], "share_pct": 12.5}],
                            "infra_clusters": [], "insider_share_pct": 12.5, "linked_to_deployer": []},
        "developer_history": {"deployer": "DeployerSample111", "previous_tokens": [],
                              "evaluated_count": 2, "verified_count": 2, "held_unverified_count": 0,
                              "abandoned_count": 1, "behavior_score": 61},
        "liquidity_stress": {"depth_token_side_usd": 1432846.0, "absorb_10pct_usd": 159205.1,
                             "scenarios": [{"sellers": "top2 wallets", "sell_usd": 420000.0, "est_impact_pct": 22.7}]},
        "scam_patterns": {"matched_count": 2, "total": 6, "patterns": [
            {"name": "Mutable metadata", "matched": True, "evidence": "update authority sample"},
            {"name": "Dilution overhang", "matched": True, "evidence": "FDV/mcap=2.1x (sample)"},
            {"name": "Authority-retained launch", "matched": False, "evidence": "authorities revoked (sample)"}]},
        "token_timeline": [
            {"when": "2024-01-31 16:00 UTC", "label": "Token created", "detail": "by DeployerSample111"},
            {"when": "2024-03-19 03:11 UTC", "label": "First tracked pool", "detail": "JUP / SOL"}],
        "sell_simulation": {"status": "ok", "ok": True, "err": None, "amount_usd_target": 1000.0,
                            "holder": "WalletSample111", "units_consumed": 42123, "price_impact_pct": 0.42},
        "provenance": [{"source": "sample", "endpoint": "fixture", "cached": True, "at": "2026-12-14T00:00:00+00:00"}],
    }


CHECKING_HTML = """
<div id="checking" class="checking" role="status" aria-live="polite" hidden>
  <div class="checking-card">
    <div class="spinner"></div>
    <div class="checking-title">Checking token…</div>
    <div class="checking-sub">CoinGecko market data · Solana mint checks · DEX pools</div>
    <div class="skeleton"><span></span><span></span><span></span></div>
  </div>
</div>
"""

CHECKING_SCRIPT = """
<script>
document.querySelectorAll('form.search-form, form.wallet-form').forEach(function (f) {
  // Normal navigation (bookmarkable URL, working Back button); the overlay
  // stays painted on this page while the browser loads the report.
  f.addEventListener('submit', function () {
    var overlay = document.getElementById('checking');
    if (overlay) { overlay.hidden = false; }
    var sub = document.querySelector('.checking-sub');
    if (sub) {
      var stages = ['Fetching CoinGecko market data…', 'Checking Solana mint + holders…', 'Scoring risk…', 'Still working — public APIs are slow…'];
      var si = 0;
      setInterval(function () { si = Math.min(si + 1, stages.length - 1); sub.textContent = stages[si]; }, 2500);
    }
    var btn = f.querySelector('button[type="submit"], button');
    if (btn) { btn.disabled = true; btn.textContent = 'Checking…'; }
  });
});
document.addEventListener('keydown', function (e) {
  if (e.key === '/' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) {
    e.preventDefault();
    var q = document.querySelector('form.search-form input[name="q"]');
    if (q) { q.focus(); }
  }
});
var cw = document.getElementById('connect-wallet');
if (cw) {
  cw.addEventListener('click', async function () {
    var provider = (window.phantom && window.phantom.solana) || window.solana;
    if (!provider) { alert('No Solana wallet detected — install Phantom to auto-fill your address.'); return; }
    try {
      var r = await provider.connect();
      var key = String((r.publicKey && r.publicKey.toString()) || '');
      var input = document.querySelector('form.wallet-form input[name="address"]');
      if (input && key) { input.value = key; }
    } catch (e) { /* user rejected or wallet locked: paste manually instead */ }
  });
}
</script>
"""


FLAG_EXPLAINERS = {
    "freeze authority": "The token creator kept a key that can freeze any holder's tokens — wallets can be blocked from selling or transferring, even if you bought legitimately.",
    "mint authority": "The creator can create brand-new tokens at will. If they mint and sell a flood of new supply, the value of existing holders' tokens can be diluted toward zero.",
    "permanent delegate": "A delegate key can move or burn tokens directly out of ANY wallet at any time, bypassing holder consent entirely. This is one of the most dangerous Token-2022 settings.",
    "transfer hook": "An external program runs on every transfer and can block or modify transactions. Legitimate uses exist (compliance), but it can also silently prevent selling.",
    "frozen by default": "New token accounts start frozen and must be individually unfrozen by an authority — transfers can be stopped until they choose to allow them.",
    "transfer fee": "A percentage of every transfer is withheld by the mint's configuration. Check who receives those fees — they may not go to holders.",
    "mutable": "Whoever holds the update authority can change the token's name, symbol, or image after launch — a common impersonation/rebrand rug pattern.",
    "concentration": "A small number of wallets control most of the supply. If they sell together, price impact can be severe even if the contract itself is honest.",
    "wallet-classified share": "After separating pool vaults and locked/staked accounts, the remaining wallets still control this share — this is the supply that can actually be sold.",
    "linked wallets": "Several large wallets were funded from the same source, suggesting they may be one operator presenting as many independent holders.",
    "bundler-like": "Many wallets acquired tokens within the same short launch window — a coordinated-launch pattern often used to distribute supply to insider wallets.",
    "thin total dex liquidity": "Tracked pool reserves are very small, so even modest buys/sells move the price violently and exits may be impossible at quoted prices.",
    "honeypot": "GeckoTerminal intel flags this token as a honeypot — buys may succeed while sells are blocked. Verify independently before interacting.",
    "abandoned": "This wallet launched earlier tokens whose pools are now effectively empty — a pattern associated with serial launch-and-abandon behaviour.",
    "below all-time high": "Context, not danger by itself: the token has already lost most of its peak value, which often means early holders exited at others' expense.",
    "below-spot": "The quote trails the reference price after route/pool costs — you would receive less value than the market price implies.",
}


def svg_relationship_graph(report):
    """Deployer/funders → holder wallets SVG (deterministic layout, escaped)."""
    creator = report.get("creator") or {}
    clusters = report.get("wallet_clusters") or {}
    accounts = [a for a in (report.get("largest_accounts") or [])
                if a.get("classification") == "wallet"][:5]
    funders = []
    seen_f = set()
    for c in clusters.get("clusters") or []:
        if c.get("funder") and c["funder"] not in seen_f:
            seen_f.add(c["funder"])
            funders.append(c["funder"])
    if creator.get("funding_source") and creator["funding_source"] not in seen_f:
        funders.insert(0, creator["funding_source"])
    funders = funders[:3]
    if not accounts and not creator.get("deployer"):
        return "<p class='muted'>No wallet relationships could be mapped from available data.</p>"

    def _short(addr):
        addr = str(addr or "")
        return f"{addr[:6]}…{addr[-4:]}" if len(addr) > 12 else addr

    parts = ["<svg viewBox='0 0 880 300' class='graph' role='img' aria-label='Wallet relationship graph'>"]
    holder_y = {}
    for i, acct in enumerate(accounts):
        holder_y[i] = 36 + i * 56
    # funder nodes (left), deployer top-left when known
    left_nodes = []
    if creator.get("deployer"):
        left_nodes.append(("DEPLOYER", creator["deployer"]))
    for f in funders:
        left_nodes.append(("FUNDER", f))
    for j, (kind, addr) in enumerate(left_nodes[:4]):
        y = 40 + j * 64
        color = "#e11d48" if kind == "DEPLOYER" else "#f59e0b"
        parts.append(
            f"<rect x='16' y='{y}' width='210' height='40' rx='10' fill='rgba(225,29,72,.14)' stroke='{color}'/>"
            f"<text x='28' y='{y + 17}' fill='#f8fafc' font-size='11' font-weight='700'>{esc(kind)}</text>"
            f"<text x='28' y='{y + 32}' fill='#a8a0a0' font-size='11'>{esc(_short(addr))}</text>"
        )
        for i, acct in enumerate(accounts):
            if acct.get("funding_source") == addr or (kind == "DEPLOYER" and acct.get("owner") == addr):
                parts.append(
                    f"<line x1='226' y1='{y + 20}' x2='640' y2='{holder_y[i] + 17}' stroke='{color}' stroke-width='1.6' opacity='0.75'/>"
                )
    for i, acct in enumerate(accounts):
        y = holder_y[i]
        parts.append(
            f"<rect x='640' y='{y}' width='224' height='40' rx='10' fill='rgba(56,189,248,.10)' stroke='#38bdf8'/>"
            f"<text x='652' y='{y + 17}' fill='#f8fafc' font-size='11' font-weight='700'>HOLDER #{i + 1}</text>"
            f"<text x='652' y='{y + 32}' fill='#a8a0a0' font-size='11'>{esc(_short(acct.get('owner')))} · {esc(acct.get('ui_amount'))}</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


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
    change24 = snap.get("change_24h_pct")
    try:
        change24_val = float(change24)
        move_class = "up" if change24_val >= 0 else "down"
        move_text = _fmt_pct(change24_val)
    except (TypeError, ValueError):
        move_class, move_text = "med", "n/a"

    if snap.get("image_url"):
        avatar_html = f"<img class='token-logo' src='{esc(snap.get('image_url'))}' alt='{esc(symbol)} logo'>"
    else:
        avatar_html = f"<div class='avatar'>{esc((name or '?')[0].upper())}</div>"

    _flag_parts = []
    for f in report.get("flags", []):
        _expl = ""
        _t = str(f.get("title") or "").lower()
        for _kw, _txt in FLAG_EXPLAINERS.items():
            if _kw in _t:
                _expl = (f"<details class='flag-explain'><summary>Explain this warning</summary>"
                         f"<p>{esc(_txt)}</p></details>")
                break
        _flag_parts.append(
            f"<div class='flag {esc(f.get('level'))}'><span class='sev {esc(f.get('level'))}'>{esc(f.get('level'))}</span>"
            f"<div style='min-width:0'><b>{esc(f.get('title'))}</b><br><span class='muted'>{esc(f.get('detail'))}</span>{_expl}</div></div>"
        )
    flags_html = "".join(_flag_parts) or "<p class='muted'>No flags.</p>"

    narrative_html = "".join(f"<li>{esc(s)}</li>" for s in report.get("narrative", []))

    pools = report.get("pools") or []
    if pools:
        def _short_addr(addr):
            addr = str(addr or "")
            return f"{addr[:4]}…{addr[-4:]}" if len(addr) > 10 else addr

        rows = "".join(
            "<tr>"
            f"<td>{esc(p.get('name'))}<br><code>{esc(_short_addr(p.get('address')))}</code></td><td>{esc(p.get('dex'))}</td>"
            f"<td class='num'>{_fmt_usd(p.get('reserve_usd'), 0)}</td>"
            f"<td class='num'>{_fmt_usd(p.get('volume24h_usd'), 0)}</td>"
            f"<td class='num'>{_fmt_usd(p.get('price_usd')) if p.get('is_base') else '— (token is quote side)'}</td>"
            "</tr>"
            for p in pools
        )
        pools_html = (
            f"<p class='muted'>Source: {esc(report.get('pools_source'))} · "
            f"Total reserves across pools shown: <b>{_fmt_usd(report.get('total_pool_reserve_usd'), 0)}</b></p>"
            "<div class='scroll-x'><table><thead><tr><th>Pool</th><th>DEX</th><th>Reserve (USD)</th>"
            f"<th>24h volume (USD)</th><th>Token price in pool</th></tr></thead><tbody>{rows}</tbody></table></div>"
        )
    else:
        pools_html = "<p class='muted'>No pool data available for this token from currently configured sources.</p>"

    comps = report.get("comparables") or []
    comps_html = ""
    if comps:
        chips = "".join(
            f"<span class='chip'>{esc(c.get('name'))} ({esc(c.get('symbol'))}) · <b>{_fmt_pct(c.get('change_24h_pct'))}</b></span>"
            for c in comps
        )
        comps_html = f"<section class='card'><h2>Same-category comparables (24h)</h2><div class='chips'>{chips}</div></section>"

    if mint.get("exists"):
        mint_rows = "".join(
            f"<tr><td>{esc(label)}</td><td>{esc(value)}</td></tr>"
            for label, value in [
                ("Supply (uiAmount)", mint.get("ui_supply")),
                ("Decimals", mint.get("decimals")),
                ("Mint authority", mint.get("mint_authority") or ("unknown (not read)" if mint.get("authorities_unknown") else "none (revoked)")),
                ("Freeze authority", mint.get("freeze_authority") or ("unknown (not read)" if mint.get("authorities_unknown") else "none (revoked)")),
                ("Program", mint.get("owner_program")),
            ]
        )
        mint_html = f"<div class='scroll-x'><table><tbody>{mint_rows}</tbody></table></div>"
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
            f"<li><b>{esc(e.get('name'))}</b>: {esc(', '.join(
                f'{k}={_fmt_val(v)}' for k, v in list((e.get('state') or {}).items())
                if v not in (None, [], {})) or 'enabled')}</li>"
            for e in exts
        )
        deep_parts.append(f"<h3>Token-2022 extensions</h3><ul class='narrative'>{items}</ul>")
    conc = report.get("concentration") or {}
    if conc:
        supply_ui = mint.get("ui_supply") or 0
        rows = ""
        for rank, acct in enumerate(report.get("largest_accounts") or [], 1):
            share = (acct.get("ui_amount") or 0) / supply_ui * 100 if supply_ui else 0
            rows += (f"<tr><td>#{rank}</td><td><code>{esc(acct.get('address'))}</code></td>"
                     f"<td class='num'>{esc(acct.get('ui_amount'))}</td><td class='num'>{share:.2f}%</td>"
                     f"<td>{esc(acct.get('classification') or '—')}</td></tr>")
        deep_parts.append(
            f"<h3>Holder concentration (token accounts)</h3>"
            f"<p>top1 {esc(conc.get('top1_pct'))}% · top5 {esc(conc.get('top5_pct'))}% · "
            f"top10 {esc(conc.get('top10_pct'))}% · top20 {esc(conc.get('top20_pct'))}% "
            + (f"· <b>wallet-classified top10 {esc(conc.get('wallet_top10_pct'))}%</b> "
               if conc.get("wallet_top10_pct") is not None else "")
            + "<span class='muted'>(accounts incl. pool vaults/CEX wallets, not unique holders)</span></p>"
            f"<div class='scroll-x'><table><thead><tr><th>#</th><th>Token account</th><th>UI amount</th><th>Share</th><th>Class</th></tr></thead><tbody>{rows}</tbody></table></div>"
        )
    creator = report.get("creator") or {}
    if creator:
        if creator.get("known"):
            deep_parts.append(
                f"<h3>Creator fingerprint</h3><p>Minted by <code>{esc(creator.get('deployer'))}</code> "
                f"({esc(creator.get('deployer_tx_count_observed'))} signer txs observed"
                f"{' (capped)' if creator.get('capped') else ''})"
                + (f" · funded by <code>{esc(creator.get('funding_source'))}</code>"
                   if creator.get("funding_source") else "")
                + "</p>"
            )
        else:
            deep_parts.append(f"<details><summary><b>Creator fingerprint — unknown</b></summary><p class='muted'>{esc(creator.get('note'))}</p></details>")
    metadata = report.get("metadata") or {}
    if metadata:
        if metadata.get("exists"):
            deep_parts.append(
                f"<h3>Metaplex metadata</h3><p>PDA <code>{esc(metadata.get('pda'))}</code>, "
                f"mutable: <b>{esc(str(metadata.get('is_mutable')).lower())}</b>, update authority "
                f"<code>{esc(metadata.get('update_authority'))}</code></p>"
            )
        else:
            deep_parts.append("<details><summary><b>Metaplex metadata — none found</b></summary><p class='muted'>no metadata PDA found for this mint</p></details>")
    gt_info = report.get("gt_info") or {}
    if gt_info:
        _gt_bits = []
        if gt_info.get("gt_score") is not None:
            _gt_bits.append(f"GT score <b>{esc(gt_info.get('gt_score'))}</b>")
        if gt_info.get("is_honeypot") is not None:
            _gt_bits.append(f"honeypot: <b>{esc(str(gt_info.get('is_honeypot')).lower())}</b>")
        if gt_info.get("developer_holding_percentage") is not None:
            _gt_bits.append(f"developer holding <b>{esc(gt_info.get('developer_holding_percentage'))}%</b>")
        if gt_info.get("holders") is not None:
            _gt_bits.append(f"holders <b>{esc(gt_info.get('holders'))}</b>")
        if _gt_bits:
            deep_parts.append(
                f"<h3>GeckoTerminal intel</h3><p>{' · '.join(_gt_bits)}"
                + (f" <span class='muted'>via {esc(gt_info.get('source'))}</span>" if gt_info.get("source") else "")
                + "</p>"
            )
    exit_info = report.get("exit_slippage") or {}
    if exit_info.get("status") == "ok":
        deep_parts.append(
            f"<h3>Jupiter exit check (${esc(exit_info.get('amount_usd'))} sell)</h3><p>Price impact "
            f"<b>{esc(exit_info.get('price_impact_pct'))}%</b> · below-spot gap <b>{esc(exit_info.get('gap_pct'))}%</b> · "
            f"route steps <b>{esc(exit_info.get('route_steps'))}</b></p>"
        )
    sell_info = report.get("sell_simulation") or {}
    if sell_info.get("status") == "ok":
        deep_parts.append(
            f"<h3>Sell simulation</h3><p>{'✓ succeeded' if sell_info.get('ok') else '⚠ REVERTED: ' + esc(sell_info.get('err'))} "
            f"— simulated ${esc(sell_info.get('amount_usd_target', 1000))} Jupiter sell from largest holder "
            f"<code>{esc(sell_info.get('holder'))}</code></p>"
        )
    elif sell_info.get("note"):
        deep_parts.append(
            f"<details><summary><b>Sell simulation — unavailable</b></summary>"
            f"<p class='muted'>{esc(sell_info.get('note'))} (Jupiter route simulation needs a wallet-classified large holder; quote-only slippage is in the exit check above).</p></details>"
        )
    _pats_d = report.get("scam_patterns") or {}
    if _pats_d:
        _mn = [p["name"] for p in (_pats_d.get("patterns") or []) if p.get("matched")]
        deep_parts.append(f"<h3>Scam-pattern matches</h3><p>{esc(_pats_d.get('matched_count'))}/{esc(_pats_d.get('total'))} patterns: {esc('; '.join(_mn) or 'none')}</p>")
    _stress_d = report.get("liquidity_stress") or {}
    if _stress_d.get("scenarios"):
        _scen = "; ".join(f"{s['sellers']} sell ${s['sell_usd']:,.0f} ≈ {s['est_impact_pct']}% impact" for s in _stress_d["scenarios"])
        deep_parts.append(f"<h3>Liquidity stress</h3><p>{esc(_scen)} (absorbs ~${esc(_stress_d.get('absorb_10pct_usd'))} before ~10% impact — estimate)</p>")
    _devhist_d = report.get("developer_history") or {}
    if _devhist_d:
        deep_parts.append(f"<h3>Developer history</h3><p>{esc(_devhist_d.get('verified_count'))} verified prior launch(es), {esc(_devhist_d.get('abandoned_count'))} abandoned, behavior score {esc(_devhist_d.get('behavior_score'))}/100</p>")
    _timeline_d = report.get("token_timeline") or []
    if _timeline_d:
        _tl_items = "".join(f"<li><b>{esc(ev.get('when'))}</b> — {esc(ev.get('label'))}: {esc(ev.get('detail'))}</li>" for ev in _timeline_d)
        deep_parts.append(f"<h3>Timeline</h3><ul class='narrative'>{_tl_items}</ul>")
    for label, detail in (report.get("authority_details") or {}).items():
        deep_parts.append(f"<p><b>{esc(label)} authority</b> is an SPL multisig: {esc(detail.get('m'))}-of-{esc(detail.get('n'))} signers</p>")
    deep_html = (
        f"<section class='card deep'><h2>Deep checks — extensions · concentration · creator · metadata</h2>{''.join(deep_parts)}</section>"
        if deep_parts else ""
    )

    sources_html = "".join(f"<li>{esc(s)}</li>" for s in dict.fromkeys(report.get("sources", [])))
    _prov = report.get("provenance") or []
    if _prov:
        _prov_items = "".join(
            f"<li><code>{esc(p.get('source'))}</code> {esc(p.get('endpoint'))} "
            f"{'(cached)' if p.get('cached') else '(live)'}</li>"
            for p in _prov[:15]
        )
        prov_html = (
            f"<p class='muted'>Provenance ({len(_prov)} calls this report):</p><ul>{_prov_items}</ul>"
            + (f"<p class='muted'>…and {len(_prov) - 15} more</p>" if len(_prov) > 15 else "")
        )
    else:
        prov_html = ""
    _comp = report.get("data_completeness") or {}
    completeness_html = ""
    if _comp:
        _missing = ", ".join(_comp.get("missing") or [])
        completeness_html = (
            f"<p class='muted'>Data completeness: <b>{esc(_comp.get('sections_present'))}/{esc(_comp.get('sections_total'))}</b> sections"
            + (f" (missing: {esc(_missing)} — score may be understated)" if _missing else " — complete")
            + "</p>"
        )
    notes_html = "".join(f"<li>{esc(n)}</li>" for n in report.get("notes", []))
    days = report.get("days", 7)
    sparkline = svg_sparkline(chart.get("series"))

    link_bits = []
    for label, url in (("Homepage", snap.get("homepage")),
                       ("Twitter", f"https://x.com/{snap['twitter']}" if snap.get("twitter") else None),
                       ("GitHub", snap.get("github"))):
        if url and str(url).startswith("http"):
            link_bits.append(f"<a href='{esc(url)}' target='_blank' rel='noopener'>{esc(label)}</a>")
    links_html = f"<div class='muted' style='margin-top:6px'>{' · '.join(link_bits)}</div>" if link_bits else ""

    _live_failed = any(str(n).startswith("Live lookup failed") for n in (report.get("notes") or []))
    _is_sample = "SAMPLE" in str(name) or _live_failed
    _demo_ignored = any(str(n).startswith("SAMPLE demo ignores") for n in (report.get("notes") or []))
    if _live_failed:
        sample_banner = (
            "<div class='sample-banner'>⚠ Showing a labelled SAMPLE fixture — live data was unavailable "
            "(rate limit). Numbers below are demo data, not a live quote.</div>"
        )
    elif _is_sample:
        _suffix = " Requested token ignored in demo mode (Jupiter fixture)." if _demo_ignored else ""
        sample_banner = (
            "<div class='sample-banner'>Showing SAMPLE fixture (offline demo) — "
            f"numbers below are demo data, not a live quote.{_suffix}</div>"
        )
    else:
        sample_banner = ""

    trending_bits = []
    for item in report.get("trending") or []:
        if item.get("mint"):
            label = item.get("name") or item.get("mint")
            trending_bits.append(
                f"<a href='/report?q={urllib.parse.quote(str(item['mint']))}'>{esc(label)}</a>"
            )
    trending_html = (
        f"<div class='muted' style='margin-top:4px'>Trending now: {' · '.join(trending_bits)}</div>"
        if trending_bits else ""
    )

    guard = report.get("price_guard") or {}
    guard_html = ""
    if guard:
        verdict = guard.get("verdict") or "WARN"
        v_class = {"ALLOW": "low", "WARN": "med", "BLOCK": "high"}.get(verdict, "med")
        reasons_html = "".join(f"<li>{esc(r)}</li>" for r in guard.get("reasons", []))
        presets_html = ""
        spot_val = snap.get("price_usd")
        if isinstance(spot_val, (int, float)) and spot_val > 0:
            def _preset(label, quoted, size):
                qs = urllib.parse.urlencode({"q": report.get("query"), "days": days,
                                             "quoted_price": round(quoted, 8), "trade_usd": size,
                                             **({"demo": "1"} if _is_sample else {})})
                return f"<a href='/report?{esc(qs)}'>{esc(label)}</a>"
            presets_html = (
                "<p class='muted'>Presets: "
                + " · ".join([_preset("Safe quote −1%", spot_val * 0.99, 1000),
                             _preset("Bad quote +8%", spot_val * 1.08, 1000),
                             _preset("$250k whale", spot_val, 250000)])
                + "</p>"
            )
        guard_html = f"""<section class="card"><h2>Swap price-guard {_pill(verdict, v_class)}</h2>
<div class="grid">
<div class="kpi"><div class="lbl">Deviation vs spot</div><div class="v">{_fmt_pct(guard.get('deviation_pct'))}</div></div>
<div class="kpi"><div class="lbl">Est. price impact</div><div class="v">{_fmt_pct(guard.get('estimated_impact_pct'))}</div></div>
<div class="kpi"><div class="lbl">Max safe trade</div><div class="v">{_fmt_usd(guard.get('max_safe_trade_usd'), 0)}</div></div>
<div class="kpi"><div class="lbl">Token-side depth (est.)</div><div class="v">{_fmt_usd(guard.get('token_side_depth_usd') or (guard.get('deepest_pool_reserve_usd') or 0) / 2, 0)}</div></div>
</div>
<ul class="narrative">{reasons_html}</ul>
<form class="search-form" method="GET" action="/report">
<input type="hidden" name="q" value="{esc(report.get('query'))}">
<input type="hidden" name="days" value="{esc(days)}">
{('<input type="hidden" name="demo" value="1">') if _is_sample else ''}
<label>Quoted price $ <input name="quoted_price" type="number" step="any" min="0" value="{esc(guard.get('quoted_usd') or '')}" required></label>
<label>Trade size $ <input name="trade_usd" type="number" step="any" min="0" value="{esc(guard.get('trade_size_usd') or 1000)}" required></label>
<label>Side <select name="side" aria-label="Trade side"><option value="buy"{' selected' if guard.get('side', 'buy') == 'buy' else ''}>Buy</option><option value="sell"{' selected' if guard.get('side') == 'sell' else ''}>Sell</option></select></label>
<button type="submit">Run price guard</button></form>
{presets_html}</section>"""

    _top_flag = next((f for f in (report.get("flags") or [])
                      if f.get("level") in ("high", "medium")), None)
    beginner_html = (
        f"<div class='beginner'>Plain-English take: <b>{esc(band)} risk ({esc(score)}/100)</b> — "
        f"biggest concern: {esc(_top_flag.get('title') if _top_flag else 'none flagged')}. "
        f"Confidence: {esc(report.get('score_confidence') or 'n/a')}.</div>"
        if isinstance(score, (int, float)) else ""
    )
    graph_html = ""
    if report.get("wallet_clusters") or report.get("creator"):
        graph_html = (
            f"<section class='card'><h2>Wallet relationships</h2>{svg_relationship_graph(report)}"
            "<p class='muted'>Edges = detected funding links (shared first-funder). "
            "Correlation, not proof of common control.</p></section>"
        )
    _inv_a = report.get("investigator_answer") or ""
    inv_html = (
        f"<section class='card'><h2>Investigator</h2><p><b>Q:</b> {esc(report.get('investigator_question') or '')}</p>"
        f"<p>{esc(_inv_a)}</p></section>"
        if _inv_a else ""
    )
    inv_form = (
        f"<form class='search-form' method='GET' action='/report' style='margin-top:10px'>"
        f"<input type='hidden' name='q' value='{esc(report.get('query'))}'>"
        f"<input type='hidden' name='days' value='{esc(days)}'>"
        f"{('<input type=\"hidden\" name=\"demo\" value=\"1\">') if _is_sample else ''}"
        f"<input name='ask' size='44' placeholder='Ask: why is this dangerous?' aria-label='Ask the investigator'>"
        f"<button type='submit'>Ask</button></form>"
    )

    _cur_q = urllib.parse.quote(str(report.get("query") or ""))
    _demo_suffix = "&demo=1" if _is_sample else ""
    sidebar_html = f"""<aside class="sidebar">
<div class="side-card"><h2>Safety toolkit</h2>
<nav class="side-nav">
<a href="/">Token report</a>
<a href="/report?demo=1">Offline demo</a>
<a href="/scan">Scan trending pools</a>
<a href="/report?q={_cur_q}&amp;_days={esc(days)}{_demo_suffix}">Reload this token</a>
</nav>
<form class="side-form" method="GET" action="/wallet">
<label for="side-wallet">Wallet check</label>
<input id="side-wallet" name="address" placeholder="Wallet address" required>
<button type="submit">Check wallet</button>
<button type="button" id="connect-wallet">Connect Phantom</button>
</form>
<form class="side-form" method="GET" action="/compare">
<label for="side-compare">Compare tokens</label>
<input id="side-compare" name="q" placeholder="bonk, jup" required>
<button type="submit">Compare</button>
</form>
<form class="side-form" method="GET" action="/tx">
<label for="side-tx">Tx forensics</label>
<input id="side-tx" name="signature" placeholder="Transaction signature" required>
<button type="submit">Analyze tx</button>
</form>
</div>
<div class="side-card"><h3>Quick checks</h3><div class="chips">
<a class="chip" href="/report?q=jupiter-exchange-solana">JUP</a>
<a class="chip" href="/report?q=bonk">BONK</a>
<a class="chip" href="/report?q=solana">SOL</a>
<a class="chip" href="/report?q=usd-coin">USDC</a>
<a class="chip" href="/report?q=9VSgoC7yZWs4v53cScCwfxtQbqRRzcgecahxtJu5pump">New memecoin</a>
</div></div>
<div class="side-card"><h3>Ask investigator</h3><div class="side-nav">
<a href="/report?q={_cur_q}&amp;ask={urllib.parse.quote('Why is this token dangerous?')}">Why is this dangerous?</a>
<a href="/report?q={_cur_q}&amp;ask={urllib.parse.quote('Who funded the major holders?')}">Who funded the major holders?</a>
<a href="/report?q={_cur_q}&amp;ask={urllib.parse.quote('How much can top holders sell into pool liquidity?')}">Liquidity stress test</a>
<a href="/report?q={_cur_q}&amp;ask={urllib.parse.quote('Who created this token and who funded them?')}">Developer history</a>
</div></div>
<div class="side-card"><h3>AI investigator</h3>
<p class="muted">Anthropic {'✓' if os.environ.get('ANTHROPIC_API_KEY') else '—'} · OpenAI {'✓' if os.environ.get('OPENAI_API_KEY') else '—'} · OpenRouter {'✓' if os.environ.get('OPENROUTER_API_KEY') else '—'}<br>With a key saved, Ask uses AI grounded in this report; without one, the built-in deterministic investigator answers.</p>
<form class="side-form" method="POST" action="/settings/keys">
<label for="ai-anthropic">Anthropic key</label><input id="ai-anthropic" name="anthropic_key" type="password" placeholder="sk-ant-… (blank = keep)" autocomplete="off">
<label for="ai-openai">OpenAI key</label><input id="ai-openai" name="openai_key" type="password" placeholder="sk-… (blank = keep)" autocomplete="off">
<label for="ai-openrouter">OpenRouter key</label><input id="ai-openrouter" name="openrouter_key" type="password" placeholder="sk-or-… (blank = keep)" autocomplete="off">
<button type="submit">Save keys locally</button>
</form>
<p class="muted">Keys save to your local .env only (gitignored), never shown again, never committed.</p>
</div>
<div class="side-card"><h3>Report health</h3>
<div class="side-row"><span>Confidence</span><b>{esc(report.get('score_confidence') or 'n/a')}</b></div>
<div class="side-row"><span>Data completeness</span><b>{esc((_comp or {}).get('sections_present'))}/{esc((_comp or {}).get('sections_total'))}</b></div>
<div class="side-row"><span>Provenance calls</span><b>{len(report.get('provenance') or [])}</b></div>
<div class="side-row"><span>Risk score</span><b>{esc(score)}/100 {esc(band)}</b></div>
</div>
</aside>"""

    blink_html = ""
    public_base = report.get("public_base")
    if public_base:
        _blink_params = {"q": report.get("query") or ""}
        if isinstance(snap.get("price_usd"), (int, float)) and snap.get("price_usd"):
            _blink_params["quoted_price"] = snap["price_usd"]
            _blink_params["trade_usd"] = 2500
        action_url = f"{str(public_base).rstrip('/')}/api/actions/price-check?{urllib.parse.urlencode(_blink_params)}"
        dial_url = "https://dial.to/?action=" + urllib.parse.quote(action_url, safe="")
        blink_html = f"""<section class="card"><h2>Solana Blink</h2>
<p class="muted">Open this exact check as a Blink in any compatible wallet (localhost demo — set <code>PUBLIC_BASE_URL</code> when hosted so dial.to can reach it):</p>
<p><a href="{esc(dial_url)}" target="_blank" rel="noopener"><b>Open in dial.to</b></a> · <code>{esc(action_url)}</code></p></section>"""

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} — Token due-diligence</title>
<style>{CSS}</style></head><body><main>
<header class="topbar">
<div class="brand"><span class="mark">✓</span><span>TOKEN <span class="grad">DUE-DILIGENCE</span></span></div>
<form class="search-form" method="GET" action="/report">
<input name="q" value="{esc(report.get('query'))}" size="34" required aria-label="Token" autofocus>
<select name="days" aria-label="Days">{''.join(f"<option {'selected' if str(days)==d else ''} value='{d}'>{d}d</option>" for d in ('1','7','14','30'))}</select>
<button type="submit">Run check</button>
</form>
</header>
{sample_banner}
<div class="layout">
{sidebar_html}
<div class="content">
<section class="card hero">
<div>
<div class="hero-head">{avatar_html}<div>
<h1>{esc(title)}</h1>
<div class="muted">Solana token due-diligence · <a href="/report?q=jupiter-exchange-solana&amp;days=7">JUP</a> · <a href="/report?q=solana&amp;days=7">SOL</a> · <a href="/report?q=JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN&amp;days=7">JUP by mint</a> · <a href="{'/report?demo=1&amp;q=jupiter-exchange-solana&amp;quoted_price=0.24&amp;trade_usd=1000' if _is_sample else '/report?q=jupiter-exchange-solana&amp;quoted_price=0.24&amp;trade_usd=1000'}">Price-guard demo</a> · <a href="/report?demo=1">Offline demo</a> · <a href="/scan">Scan trending</a> · <a href="/report?q=bonk">BONK</a> · <a href="/report?q=9VSgoC7yZWs4v53cScCwfxtQbqRRzcgecahxtJu5pump">New memecoin</a></div>
</div></div>
<div class="price-big">{_fmt_usd(snap.get('price_usd'))} <span class="pill {move_class}">{move_text} 24h</span></div>
{beginner_html}{links_html}{trending_html}
<div class="meta-row">
<div><div class="lbl">Rank</div><div class="val">#{esc(snap.get('rank') or 'n/a')}</div></div>
<div><div class="lbl">FDV</div><div class="val">{_fmt_usd(snap.get('fdv_usd'), 0)}</div></div>
<div><div class="lbl">Circulating supply</div><div class="val">{f"{snap.get('circulating_supply'):,.0f}" if isinstance(snap.get('circulating_supply'), (int, float)) else 'n/a'}</div></div>
</div>
</div>
<div style="text-align:center">{svg_risk_gauge(score, band)}<div style="margin-top:6px">{_pill(band + ' risk', band_class)}<div class='muted' style='margin-top:4px'>Confidence: {esc(report.get('score_confidence') or 'n/a')}</div></div></div>
</section>

<section class="grid">
<div class="kpi"><div class="lbl">Market cap</div><div class="v">{_fmt_usd(snap.get('market_cap_usd'), 0)}</div><div class="sub">CoinGecko snapshot</div></div>
<div class="kpi"><div class="lbl">24h volume</div><div class="v">{_fmt_usd(snap.get('volume_24h_usd'), 0)}</div><div class="sub">across tracked venues</div></div>
<div class="kpi"><div class="lbl">Window change</div><div class="v">{_fmt_pct(chart.get('change_pct'))}</div>{sparkline}<div class="sub">last {esc(days)} day(s)</div></div>
<div class="kpi"><div class="lbl">Top pool reserves</div><div class="v">{_fmt_usd(report.get('total_pool_reserve_usd'), 0)}</div><div class="sub">top DEX pools tracked</div></div>
</section>

<section class="card"><h2>Risk flags</h2>{flags_html}
<p class="muted">Heuristic: high=25, medium=10, low=3, info=0 (cap 100). Every point is explained by a flag above.</p></section>

<section class="card"><h2>Price — last {esc(days)} day(s)</h2>{svg_price_chart(chart.get('series'))}</section>

<section class="card"><h2>What's happening</h2><ul class="narrative">{narrative_html or "<li class='muted'>No narrative available.</li>"}</ul>{inv_form}</section>
{inv_html}

<div class="two">
<section class="card"><h2>Solana mint checks</h2>{mint_html}</section>
<section class="card"><h2>Top DEX pools &amp; liquidity</h2>{pools_html}</section>
</div>

{guard_html}
{deep_html}
{graph_html}
{blink_html}
{comps_html}

<section class="card"><h2>Sources &amp; notes</h2><ul>{sources_html}</ul>{completeness_html}
{("<ul>" + notes_html + "</ul>") if notes_html else ""}
{prov_html}
<p>Market data via <a href="https://www.coingecko.com/en/api">CoinGecko API</a>.
Solana checks via public JSON-RPC. Research tool only — not financial advice.</p></section>
</div></div>
</main>
{CHECKING_HTML}
{CHECKING_SCRIPT}
</body></html>"""


def render_wallet_dashboard(wallet_report):
    """Wallet holdings page: every holding, scored ones first-class."""
    holdings = wallet_report.get("holdings") or []
    rows = ""
    _majors_first = [h for h in holdings
                     if h.get("evaluated") or h.get("mint") in (
                         SOL_MINT, USDC_MINT, USDT_MINT,
                         "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN")]
    _rest = [h for h in holdings if h not in _majors_first]
    for h in (_majors_first + _rest)[:100]:
        ident = f"{esc(h.get('symbol') or '')} {esc(h.get('name') or '')}".strip() or esc(h.get("mint"))
        if h.get("error"):
            verdict = f"<span class='pill high'>error</span> <span class='muted'>{esc(h.get('error'))}</span>"
        elif h.get("evaluated"):
            b_class = {"Low": "low", "Medium": "med", "High": "high"}.get(h.get("band") or "", "med")
            verdict = f"{_pill(str(h.get('score')) + '/100 ' + str(h.get('band')), b_class)}"
        else:
            verdict = "<span class='muted'>not evaluated (cap)</span>"
        rows += (
            f"<tr><td>{ident}<br><code>{esc(h.get('mint'))}</code></td>"
            f"<td class='num'>{esc(h.get('ui_amount'))}</td>"
            f"<td class='num'>{_fmt_usd(h.get('price_usd'))}</td>"
            f"<td>{verdict}</td>"
            f"<td><a href='/report?q={urllib.parse.quote(str(h.get('mint')))}'>Check</a></td></tr>"
        )
    if not rows:
        rows = "<tr><td colspan='5' class='muted'>No token holdings found for this wallet.</td></tr>"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wallet check — {esc(wallet_report.get('address'))}</title>
<style>{CSS}</style></head><body><main>
<header class="topbar"><div class="brand"><span class="mark">✓</span><span>TOKEN <span class="grad">DUE-DILIGENCE</span></span></div>
<a href="/">← Token check</a> · <a href="/scan">Scan trending</a> · <a href="/report?demo=1">Offline demo</a></header>
<section class="card"><h2>Wallet holdings risk check</h2>
<p class="muted">Wallet <code>{esc(wallet_report.get('address'))}</code> · {esc(wallet_report.get('evaluated_count'))} of {esc(wallet_report.get('holdings_total') or len(holdings))} holdings fully evaluated (majors pinned first, then ranked by {esc(wallet_report.get('ranking') or 'ui_amount')}){(' · showing first 100 of ' + esc(wallet_report.get('holdings_total'))) if wallet_report.get('truncated') else ''} · read-only, nothing signed{(" · ⚠ RPC errors (holdings may be incomplete): " + esc("; ".join(wallet_report.get('errors') or []))) if wallet_report.get('errors') else ""}</p>
<div class="scroll-x"><table><thead><tr><th>Token</th><th>UI amount</th><th>Price</th><th>Risk</th><th></th></tr></thead><tbody>{rows}</tbody></table></div>
<p class="muted">Market data via <a href="https://www.coingecko.com/en/api">CoinGecko API</a> · Solana checks via public JSON-RPC · Research tool only — not financial advice.</p></section>
</main>
{CHECKING_HTML}
</body></html>"""
