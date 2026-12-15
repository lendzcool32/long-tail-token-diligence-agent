# Solana Token Due-Diligence Agent

**Don't buy a Solana token you haven't checked.** Paste a token and get a
grounded, sourced risk memo in seconds: CoinGecko market data + chart, DEX
pool liquidity depth, and Solana mint-authority checks — with every number
traceable to its API and every risk point explained by a named rule.

Built for the **Long Tail hackathon** (CoinGecko API × Superteam), **AI Agents
track**, built 13–14 Dec 2026. Stdlib-only Python ≥3.9: no `pip install`,
no build step. Market data via [CoinGecko API](https://www.coingecko.com/en/api).

## For judges: run it in 30 seconds

```bash
# Option A — dashboard (recommended)
python app.py
# open http://127.0.0.1:8000  → try jupiter-exchange-solana, solana,
# or a raw mint: JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN

# Option B — CLI memo
python agent.py jupiter-exchange-solana

# Option C — tests (offline, no keys, no network)
python -m unittest -v        # 80+ tests
```

Optional: copy `.env.example` to `.env` and add a free CoinGecko Demo key
(`COINGECKO_API_KEY`) for higher limits + onchain pool/token endpoints.
Set `COINGECKO_TIER=pro` with a Pro/Analyst key to route to
`pro-api.coingecko.com` with the `x-cg-pro-api-key` header. CoinGecko,
Solana RPC, GeckoTerminal and Jupiter calls are recorded in a per-report
provenance log (endpoint, cached/live, timestamp — failures included;
trending/token-list fetches best-effort)
shipped in the JSON report and the dashboard sources card.
Without a key the core report still works on public rate limits (some onchain sections degrade to labelled notes, and `/report?demo=1` gives an instant offline SAMPLE report); affected
sections say so explicitly instead of showing invented numbers.

## What it does

| Capability | Where | Data source |
|---|---|---|
| Token snapshot: price, mcap, rank, 24h/7d, volume, ATH | CLI memo + dashboard KPI cards | CoinGecko `/coins/{id}` |
| Price chart + volatility/range stats | Dashboard SVG chart, memo | CoinGecko `/coins/{id}/market_chart` |
| "What's happening" narrative — category-relative move, window range, liquidity, authority status. **No asserted causes.** | Memo + dashboard | Computed from the report's own numbers |
| Top DEX pools, reserves, 24h volume, per-pool price | Memo table + dashboard | CoinGecko Onchain pools API with key; labelled GeckoTerminal public fallback without |
| Solana mint checks: supply, decimals, **mint/freeze authority** | Memo + dashboard | Solana JSON-RPC `getAccountInfo` (jsonParsed) |
| **Deep checks**: Token-2022 extension traps (permanent delegate, transfer hook, default-frozen, transfer fees, pausable), holder concentration (top-10 accounts), creator fingerprint (creation tx → deployer wallet history), Metaplex metadata mutability (pure-Python PDA derivation), multisig authorities | Memo + dashboard "Deep checks" card | Solana RPC + CoinGecko `top_holders` (with key) |
| **Swap price-guard** — ALLOW/WARN/BLOCK vs your quoted price, estimated impact from deepest pool, max safe size | CLI `--price-guard`, dashboard card + presets, MCP tool, Blink endpoint | Deterministic math over report data |
| **Wallet check** — holdings via RPC, largest few fully scored | CLI `--wallet`, dashboard `/wallet?address=` | Solana RPC `getTokenAccountsByOwner` (classic + Token-2022) |
| **MCP server** — other agents call `analyze_token`, `compare_tokens`, `check_swap_price_guard`, `wallet_check` | `python mcp_server.py` (stdio JSON-RPC) | Same pipeline, structuredContent summaries |
| **Solana Blinks** — `/api/actions/price-check` + `/api/actions/attest` return unsigned SPL Memo attestation transactions for wallet signing | Dashboard Blink card (`dial.to`), Actions spec headers | Pure-Python legacy tx serializer (`solana_tx.py`) |
| **Jupiter exit simulation** — $1,000 sell quote: price impact + below-spot gap | Deep checks (best-effort) | Jupiter v6 quote API (read-only) |
| Offline **SAMPLE demo mode** (`?demo=1` / `--sample`) — instant judge-proof UI with zero live calls | Dashboard + CLI | Deterministic labelled fixture |
| **Sell-route simulation** — Jupiter swap tx simulated via RPC (sigVerify off) from the largest wallet-classified holder; reverts flagged | Deep checks (best-effort) | Jupiter v6 swap + Solana `simulateTransaction` |
| **Wallet clustering + bundler detection** — shared-funder clusters and launch-window accumulation share | Deep checks | RPC funding traces per holder (capped, labelled correlation) |
| **Developer history** — prior launches by the creator wallet, abandoned count, behavior score; funding-source trace | Deep checks | RPC holdings + CoinGecko contract resolve + GT pools |
| **Discovery scan** (`/scan`) — trending + new pools with authority quick-checks | Dashboard | GeckoTerminal pools + Solana RPC |
| **Watch webhooks** — Discord-compatible alert POSTs from `--watch` | CLI `--webhook-url` / `WATCH_WEBHOOK_URL` | Deterministic watch diffing + HTTP POST |
| **Phantom connect** (read-only address fill) + **HTTP MCP** (`POST /mcp`) | Dashboard + app server | Wallet provider detect; stdio server reused |
| Explainable risk score (0–100) with named flags | Everywhere | Transparent rules in `diligence.risk_flags` |
| Same-category comparables | Memo + dashboard | CoinGecko `/coins/markets?category=` |
| **Monitor mode**: polls on an interval, alerts on price moves ≥10%, risk-band worsening, authority appearing, pool liquidity drops ≥25% | `--watch` | Re-runs the full report; events → `watch-events.jsonl` |
| Compare mode: N tokens side-by-side | `--compare` | Full report per token |
| Static HTML export of the dashboard | `--html-out` | Same renderer as the live server |

### Modes at a glance

```bash
python app.py                                             # dashboard server
python agent.py jupiter-exchange-solana                   # memo → memo.md (+ JSON/HTML flags)
python agent.py solana jupiter-exchange-solana --compare  # comparison table
python agent.py jupiter-exchange-solana --watch --interval 60          # monitor until Ctrl+C
python agent.py jupiter-exchange-solana --watch --interval 5 --max-checks 3   # bounded demo
python agent.py <SOLANA_MINT>                             # raw-mint mode (contract resolve + RPC checks)
python agent.py --wallet <WALLET_ADDRESS>                 # wallet holdings check (largest few fully scored)
python agent.py jupiter-exchange-solana --price-guard 0.24 --trade-usd 1000   # swap ALLOW/WARN/BLOCK gate
python agent.py --sample                                  # offline SAMPLE memo (no live calls)
python app.py   # then /report?demo=1 (offline SAMPLE) · /api/report?q=bonk (JSON) · /wallet?address=<pubkey>
python mcp_server.py                                      # MCP stdio server for other agents (4 tools)
```

MCP client config (Claude Desktop / Cursor):

```json
{"mcpServers": {"token-diligence": {
    "command": "python",
    "args": ["C:/path/to/long-tail-token-diligence-agent/mcp_server.py"]}}}
```

(Use your real cloned path in `args`.) When hosting `POST /mcp` publicly,
set `MCP_AUTH_TOKEN` (Bearer) — otherwise anyone can spend your CoinGecko
quota via `analyze_token`; session ids are echoed/stateless by design. Blink endpoints live at
`/api/actions/price-check` and `/api/actions/attest` (unsigned Memo
attestation transactions — the wallet signs). Wallet checks:
`/wallet?address=<pubkey>` in the dashboard or `--wallet` on the CLI.

## How CoinGecko API is used (core data source)

Attributed in every memo/dashboard footer: *Market data via CoinGecko API*.

| Endpoint | Purpose |
|---|---|
| `GET /ping` | connectivity |
| `GET /search` | resolve ticker/name → coin id |
| `GET /coins/{id}` | snapshot, categories, Solana platform/mint address, ATH, supply |
| `GET /coins/{id}/market_chart` | chart window (default 7d): change, range, volatility, dashboard series |
| `GET /coins/markets?category=` | same-category comparables (proper category-id mapping, short timeout, best-effort) |
| `GET /onchain/networks/solana/tokens/{address}` | raw-mint basics (key required, graceful note otherwise) |
| `GET /onchain/networks/solana/tokens/{address}/pools` | top pools by reserves (key required; labelled GeckoTerminal fallback otherwise) |
| `GET /coins/solana/contract/{address}` | resolve a raw mint to its CoinGecko listing (public, no key) |
| `GET /coins/categories/list` | proper category-id mapping for comparables (no slug guessing) |
| `GET /onchain/networks/solana/tokens/{address}/top_holders` | ranked holders with percentages (keyed path) |
| `GET /onchain/networks/solana/tokens/{address}/info` | GeckoTerminal intel: GT score, honeypot flag, developer holding % (keyed path) |

Reliability: bounded retries with backoff on 429/5xx (honours `Retry-After`, capped at 5s so the demo never stalls),
60-second disk response cache (`.cache/`, monitor mode bypasses it), and
explicit `n/a` degradation — a failed section is labelled, never fabricated.

## How Solana is used

Via public JSON-RPC (`https://api.mainnet-beta.solana.com` by default,
`SOLANA_RPC_URL` to override):

- `getAccountInfo` (jsonParsed) on the mint → `uiAmount` supply, decimals,
  **mint authority** (can create new supply) and **freeze authority** (can
  freeze holder balances). Both active = scored risk flags; revoked = stated
  as a positive check, with the actual authority address shown when active.
- `getTokenSupply` fallback; Solana Explorer links in every report.
- `getTokenLargestAccounts` for concentration, then owner-program classification (`getMultipleAccounts`): wallet-classified (System Program) vs staked vs program vaults, so the flag uses free-to-sell share. Public RPC fast-fails this heavy call (429 after ~15s server-side) — one short attempt, then an explicit note; with a CoinGecko key the `top_holders` endpoint is used instead.
- Creation-tx tracing: paged `getSignaturesForAddress` on the mint → oldest tx fee-payer = deployer, then deployer's observed history. Capped (2 pages × 250 signatures) — heavily traded tokens honestly report "unknown" rather than guessing.
- Metaplex metadata PDA derived in pure Python (seeds `["metadata", program, mint]`, SHA-256 + ed25519 off-curve bump search — no SDK), then Borsh-parsed for update authority + `is_mutable`.
- Token-2022: `jsonParsed` extensions are audited individually (permanent delegate / transfer hook / default-frozen = high flags).
- Read-only by design: the agent never signs, holds funds, or trades —
  per the track FAQ, research/monitoring/reporting agents are welcome, and
  this one's autonomy is *watching and alerting*, which is exactly the
  "acts reliably on its own" lens for this track. The one signing-adjacent
  surface is Blinks: `/api/actions/attest` returns an *unsigned* Memo
  attestation transaction that only the user's wallet ever signs.

## Architecture

```
                ┌──────────────────── CoinGecko API ────────────────────┐
query ──► resolve coin/mint ──► snapshot · chart · comparables · pools ─┤
                    │                                                   └──────────────┬──┘
                    ├──► Solana RPC: mint authorities + supply ──────┐            │
                    │                                                ▼            ▼
                    └──────────────► build_report ──► risk flags/score ──► narrative (grounded)
                                                              │
              ┌───────────────────────────────────────────────┼────────────────────────┐
              ▼                                               ▼                        ▼
        markdown memo (CLI)                         HTML dashboard (app.py /   JSON report + watch
                                                    --html-out, inline SVG)    alerts (JSONL events)
```

## Risk heuristic (transparent, auditable)

Weights: high = 25, medium = 10, low = 3, info = 0 (cap 100).
Bands: Low < 20 · Medium < 50 · High ≥ 50.
Rules (`diligence.risk_flags`): freeze authority active (high); mint
authority active; mint not found; ≥90% / ≥70% below ATH; |24h move| ≥ 20%;
24h volume < 0.5% of market cap; thin total pool liquidity (<$100k medium,
<$1M low); >80% of pool reserves in one venue; high chart volatility;
rank > 500; circulating < total supply; **Token-2022 traps** (permanent
delegate / transfer hook / default-frozen = high, transfer fees by size,
pausable, mint-close authority); **FDV ≥10×/≥3× market cap** dilution;
**young pool** (<7d oldest top pool) and **young mint** (<7d/<30d) ages;
**volume >5× reserves** churn heuristic; extreme buy/sell imbalance;
**top-10 account concentration** (owner-classified wallet share when available, raw upper-bound otherwise); **fresh deployer
wallet**; **mutable metadata** (Metaplex PDA or Token-2022 update authority);
no homepage/socials. The memo prints the flag behind every point — if a
flag is wrong, you can see exactly why it fired.

## Demo video (3 minutes)

Intro animation first: `assets/demo-intro.mp4` (optional 8-second Blender
title sequence — play it, then cut to the terminal).

| Time | Shot | Say |
|---|---|---|
| 0:00–0:10 | Title animation | "Solana tokens move fast. This checks one before you buy." |
| 0:10–0:50 | Dashboard **SAMPLE demo** (`/report?demo=1` — instant, no API roulette): gauge, flags-first, KPI cards, chart | "Flags explain the score before you scroll; every number is sourced" |
| 0:50–1:20 | Scroll SAMPLE: narrative + pools + deep checks (classification, mutable metadata, Jupiter exit) | "Even Jupiter's metadata is mutable — deep checks catch what price charts miss" |
| 1:20–1:50 | **Live** CLI one shot: `python agent.py bonk` (may take ~10s; if rate-limited, say so on camera and cut to `--sample`) | "Same engine, live data, honest failures — never a substituted token" |
| 1:50–2:20 | Swap price-guard presets on the dashboard: Bad quote +8% → WARN (deviation flagged), hero 0.24 quote → BLOCK, Safe −1% → ALLOW | "It doesn't just score tokens — it gates the trade" |
| 2:20–2:40 | Bonus surfaces, pick one: MCP `tools/list` or Blink `dial.to` link or wallet check | "Other agents can call it; wallets can open it as a Blink" |
| 2:40–3:00 | `python -m unittest -v` → 80+ OK; attribution footer | "Judge-runnable from this README, zero installs, works offline in demo mode" |

Demo video link (≤3 min, anyone-with-link):
<!-- TODO(submitter): paste YouTube/Loom/X link here before submitting. -->

Screenshots (live dashboard on this repo's latest code):

![Dashboard hero: risk gauge, plain-English take, KPIs and sparkline](screenshots/1-dashboard.png)

![Deep checks: creator fingerprint, Metaplex metadata, sell simulation, scam patterns, timeline](screenshots/2-deep.png)

![Pools, sources, data completeness and per-call provenance](screenshots/3-pools.png)

Live examples captured from real runs: [`example-jupiter-memo.md`](example-jupiter-memo.md) ·
[`example-compare.md`](example-compare.md) ·
[`example-jupiter-dashboard.html`](example-jupiter-dashboard.html) (open in any browser) ·
[`example-t22-memo.md`](example-t22-memo.md) (Token-2022 pump.fun mint: extensions + 0-day pool flags live)

## Limitations (honest list)

- Public no-key CoinGecko limits are strict; heavy demoing may 429 (short timeouts + cache mitigate; a free key fixes it; the default token falls back to labelled SAMPLE, and `/report?demo=1` always works instantly).
- Holder concentration: without a key it uses public RPC `getTokenLargestAccounts`, which rate-limits hard (fast-fail + labelled note); with a key it uses CoinGecko `top_holders`. Either way shares are owner-classified when classification succeeds.
- The score covers mint authority, liquidity, market structure and momentum — not contract audits, teams, or unlock schedules.
- Pool reserves are the top-10 pools shown, labelled by source; GeckoTerminal fallback data is CoinGecko-family but not the CoinGecko Onchain API.

## Layout

```
app.py            dashboard server (127.0.0.1, stdlib http.server)
dashboard.py      report → HTML renderer + inline-SVG price chart (escaped, no external assets)
agent.py          CLI: memo / compare / watch / wallet / price-guard / sample, .env loader
mcp_server.py     MCP stdio server (analyze_token, compare_tokens, check_swap_price_guard, wallet_check)
solana_tx.py      unsigned SPL Memo transaction serializer for Blinks attestation
diligence.py      CoinGecko + Solana RPC + pools clients, risk flags, narrative, alerts, cache/retries
test_diligence.py + test_dashboard.py + test_mcp.py   80+ offline tests (fixtures/mocks, no network)
assets/           demo-intro.mp4 (Blender title animation for the demo video)
```
