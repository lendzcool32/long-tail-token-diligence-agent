"""HTML dashboard rendering for a diligence report.

Pure functions (report dict -> HTML string) so the same renderer powers
the live server (app.py), static HTML exports (--html-out), and tests.
All report-derived strings are HTML-escaped; the page uses no external
assets (inline CSS, server-generated inline SVG chart/gauge/sparkline).
"""

from __future__ import annotations

import html
import math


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
    return (
        f"<svg viewBox='0 0 {width} {height}' role='img' aria-label='price chart' class='chart'>"
        "<defs><linearGradient id='priceFill' x1='0' y1='0' x2='0' y2='1'>"
        "<stop offset='0%' stop-color='#e11d48' stop-opacity='0.38'/>"
        "<stop offset='100%' stop-color='#e11d48' stop-opacity='0.02'/></linearGradient></defs>"
        f"{grid}"
        f"<polygon fill='url(#priceFill)' points='{area}'/>"
        f"<polyline fill='none' stroke='#e11d48' stroke-width='2.5' stroke-linejoin='round' stroke-linecap='round' points='{polyline}'/>"
        f"<circle cx='{coords[-1][0]:.1f}' cy='{coords[-1][1]:.1f}' r='4.5' fill='#e11d48'/>"
        f"<text x='{left}' y='12' fill='#94a3b8' font-size='11'>high {_fmt_usd(hi)}</text>"
        f"<text x='{left}' y='{height - 8}' fill='#94a3b8' font-size='11'>low {_fmt_usd(lo)}</text>"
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
        "<svg viewBox='0 0 140 140' class='gauge' role='img' aria-label='risk score'>"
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


def _pill(text, css_class):
    return f"<span class='pill {css_class}'>{esc(text)}</span>"


CSS = """
*{box-sizing:border-box} ::selection{background:#e11d48;color:#fff}
html{scroll-behavior:smooth}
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
@keyframes fadeUp{from{opacity:0;transform:translateY(16px)}to{opacity:1;transform:none}}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes shimmer{to{background-position:-200% 0}}
@keyframes pulseSoft{0%,100%{opacity:1}50%{opacity:.55}}
.chart{animation:fadeUp .8s .25s cubic-bezier(.16,1,.3,1) both}
.gauge{animation:fadeUp .7s .15s cubic-bezier(.16,1,.3,1) both}
button{box-shadow:inset 0 1px 0 rgba(255,255,255,.45),0 6px 20px rgba(225,29,72,.40);transition:filter .15s,transform .15s}
button:hover{transform:translateY(-1px)} button:disabled{opacity:.65;transform:none}
.checking{position:fixed;inset:0;z-index:60;display:grid;place-items:center;background:rgba(4,2,3,.74);backdrop-filter:blur(7px)}
.checking[hidden]{display:none!important}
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
@media (prefers-reduced-motion: reduce){*{animation:none!important;transition:none!important}}
"""


CHECKING_HTML = """
<div id="checking" class="checking" hidden>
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
document.querySelectorAll('form.search-form').forEach(function (f) {
  f.addEventListener('submit', function (e) {
    e.preventDefault();
    var overlay = document.getElementById('checking');
    if (overlay) { overlay.hidden = false; }
    var btn = f.querySelector('button[type="submit"], button');
    if (btn) { btn.disabled = true; btn.textContent = 'Checking…'; }
    var url = f.action + '?' + new URLSearchParams(new FormData(f)).toString();
    fetch(url).then(function (r) { return r.text(); }).then(function (t) {
      document.open(); document.write(t); document.close();
      window.scrollTo(0, 0);
    }).catch(function () { f.submit(); });
  });
});
</script>
"""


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

    flags_html = "".join(
        f"<div class='flag {esc(f.get('level'))}'><span class='sev {esc(f.get('level'))}'>{esc(f.get('level'))}</span>"
        f"<div><b>{esc(f.get('title'))}</b><br><span class='muted'>{esc(f.get('detail'))}</span></div></div>"
        for f in report.get("flags", [])
    ) or "<p class='muted'>No flags.</p>"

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
                ("Mint authority", mint.get("mint_authority") or "none (revoked)"),
                ("Freeze authority", mint.get("freeze_authority") or "none (revoked)"),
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
            f"<li><b>{esc(e.get('name'))}</b>: {esc(', '.join(f'{k}={v}' for k, v in list((e.get('state') or {}).items())[:3]) or 'enabled')}</li>"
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
                     f"<td class='num'>{esc(acct.get('ui_amount'))}</td><td class='num'>{share:.2f}%</td></tr>")
        deep_parts.append(
            f"<h3>Holder concentration (token accounts)</h3>"
            f"<p>top1 {esc(conc.get('top1_pct'))}% · top5 {esc(conc.get('top5_pct'))}% · "
            f"top10 {esc(conc.get('top10_pct'))}% · top20 {esc(conc.get('top20_pct'))}% "
            "<span class='muted'>(accounts incl. pool vaults/CEX wallets, not unique holders)</span></p>"
            f"<div class='scroll-x'><table><thead><tr><th>#</th><th>Token account</th><th>UI amount</th><th>Share</th></tr></thead><tbody>{rows}</tbody></table></div>"
        )
    creator = report.get("creator") or {}
    if creator:
        if creator.get("known"):
            deep_parts.append(
                f"<h3>Creator fingerprint</h3><p>Minted by <code>{esc(creator.get('deployer'))}</code> "
                f"({esc(creator.get('deployer_tx_count_observed'))} signer txs observed"
                f"{' (capped)' if creator.get('capped') else ''})</p>"
            )
        else:
            deep_parts.append(f"<h3>Creator fingerprint</h3><p class='muted'>unknown — {esc(creator.get('note'))}</p>")
    metadata = report.get("metadata") or {}
    if metadata:
        if metadata.get("exists"):
            deep_parts.append(
                f"<h3>Metaplex metadata</h3><p>PDA <code>{esc(metadata.get('pda'))}</code>, "
                f"mutable: <b>{esc(metadata.get('is_mutable'))}</b>, update authority "
                f"<code>{esc(metadata.get('update_authority'))}</code></p>"
            )
        else:
            deep_parts.append("<h3>Metaplex metadata</h3><p class='muted'>no metadata PDA found for this mint</p>")
    for label, detail in (report.get("authority_details") or {}).items():
        deep_parts.append(f"<p><b>{esc(label)} authority</b> is an SPL multisig: {esc(detail.get('m'))}-of-{esc(detail.get('n'))} signers</p>")
    deep_html = (
        f"<section class='card deep'><h2>Deep checks — extensions · concentration · creator · metadata</h2>{''.join(deep_parts)}</section>"
        if deep_parts else ""
    )

    sources_html = "".join(f"<li>{esc(s)}</li>" for s in dict.fromkeys(report.get("sources", [])))
    notes_html = "".join(f"<li>{esc(n)}</li>" for n in report.get("notes", []))
    days = report.get("days", 7)
    sparkline = svg_sparkline(chart.get("series"))

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)} — Token due-diligence</title>
<style>{CSS}</style></head><body><main>
<header class="topbar">
<div class="brand"><span class="mark">✓</span><span>TOKEN <span class="grad">DUE-DILIGENCE</span></span></div>
<form class="search-form" method="GET" action="/report">
<input name="q" value="{esc(report.get('query'))}" size="34" required aria-label="Token">
<select name="days" aria-label="Days">{''.join(f"<option {'selected' if str(days)==d else ''} value='{d}'>{d}d</option>" for d in ('1','7','14','30'))}</select>
<button type="submit">Run check</button>
</form>
</header>

<section class="card hero">
<div>
<div class="hero-head">{avatar_html}<div>
<h1>{esc(title)}</h1>
<div class="muted">Solana token due-diligence · <a href="/report?q=jupiter-exchange-solana&amp;days=7">JUP</a> · <a href="/report?q=solana&amp;days=7">SOL</a> · <a href="/report?q=JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN&amp;days=7">JUP by mint</a></div>
</div></div>
<div class="price-big">{_fmt_usd(snap.get('price_usd'))} <span class="pill {move_class}">{move_text} 24h</span></div>
<div class="meta-row">
<div><div class="lbl">Market cap</div><div class="val">{_fmt_usd(snap.get('market_cap_usd'), 0)}</div></div>
<div><div class="lbl">Rank</div><div class="val">#{esc(snap.get('rank') or 'n/a')}</div></div>
<div><div class="lbl">Query</div><div class="val">{esc(report.get('query'))}</div></div>
<div><div class="lbl">Window</div><div class="val">last {esc(days)} day(s)</div></div>
</div>
</div>
<div>{svg_risk_gauge(score, band)}{_pill(band + ' risk', band_class)}</div>
</section>

<section class="grid">
<div class="kpi"><div class="lbl">Market cap</div><div class="v">{_fmt_usd(snap.get('market_cap_usd'), 0)}</div><div class="sub">CoinGecko snapshot</div></div>
<div class="kpi"><div class="lbl">24h volume</div><div class="v">{_fmt_usd(snap.get('volume_24h_usd'), 0)}</div><div class="sub">across tracked venues</div></div>
<div class="kpi"><div class="lbl">Window change</div><div class="v">{_fmt_pct(chart.get('change_pct'))}</div>{sparkline}<div class="sub">last {esc(days)} day(s)</div></div>
<div class="kpi"><div class="lbl">Top pool reserves</div><div class="v">{_fmt_usd(report.get('total_pool_reserve_usd'), 0)}</div><div class="sub">top DEX pools tracked</div></div>
</section>

<section class="card"><h2>Price — last {esc(days)} day(s)</h2>{svg_price_chart(chart.get('series'))}</section>

<section class="card"><h2>What's happening</h2><ul class="narrative">{narrative_html or "<li class='muted'>No narrative available.</li>"}</ul></section>

<section class="card"><h2>Risk flags</h2>{flags_html}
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
</main>
{CHECKING_HTML}
{CHECKING_SCRIPT}
</body></html>"""
