# Read-only WebSocket price previews

The strategy dialog subscribes directly from the authenticated browser to public exchange WebSockets. No signing SDK, credentials, custody, orders, backend socket proxy, execution quote mutation, or price HTTP polling is involved. `/api/live/price` remains an authenticated read-only compatibility endpoint, unused by the visible previews.

Only the selected supported metadata row is subscribed. Its exact symbol/denomination is retained; Lighter uses that deployment's metadata `asset_id`. Aster's symbol digest and Extended's synthetic asset ID remain catalog/execution identities, **not** public WebSocket indices. Neither is coerced to a JS number or substituted for the public market name. Entropy retains `io:` and does not subscribe to the similarly named native market.

## Sources and wire contracts

Official documentation was read before selecting browser-direct streams. Some GitBook HTML/Markdown fetches returned 403; indexed official documentation and official SDK/documentation sources were used instead. Extended's current introduction mentions Arc, but its documented Starknet host/configuration still matches the existing adapter and was independently exercised; no deployment migration is made.

| Deployment | Public socket / subscription | State semantics |
| --- | --- | --- |
| Hyperliquid native | `wss://api.hyperliquid.xyz/ws`, `{method:"subscribe",subscription:{type:"l2Book",coin:exactSymbol}}` | Full `WsBook` snapshots (`levels`, `time`); no precision aggregation or compressed `l2` diffs. |
| Entropy io | Same Hyperliquid transport, exact `io:…` coin | Separate HIP-3 namespace, not a fallback to native. |
| Aster V3 | `wss://fstream.asterdex.com/ws/<lowercase-wire-symbol>@bookTicker` | Complete best bid/offer per update; validate exact response `s`, increasing `u`, positive quantities and event `E`. No depth-bootstrap REST. |
| Extended Starknet | `wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks/<exact-name>?depth=1` | Best bid/ask are always snapshots. Validate exact `data.m`, `SNAPSHOT`, consecutive `seq`, positive quantities and `ts`; reconnect rather than apply unexpected deltas. |
| Lighter Core | `wss://mainnet.zklighter.elliot.ai/stream?readonly=true`, `order_book/<selected-ID>` | Initial `subscribed/order_book` snapshot then absolute-size deltas; size zero deletes a level. |
| Lighter RH | `wss://api.rh.lighter.xyz/stream?readonly=true`, RH's own `order_book/<selected-ID>` | Separate exchange, same protocol; never use Core's host or market IDs. |

Lighter response channels use colons. Each delta must have `begin_nonce == previous nonce`; offset must increase, **not** be consecutive. Reconnect obtains a fresh snapshot and resets sequence state. Application ping/pong and periodic public keepalive are supported. Hyperliquid unsubscribes with the same subscription object. Lighter unsubscribes with the slash-form channel. URL-selected Aster/Extended feeds unsubscribe by closing their dedicated sockets. Native WebSocket protocol ping/pong is handled by the browser.

Sources:
- https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket
- https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions
- https://docs.entropy.io/
- https://docs.asterdex.com/for-developers/aster-api/api-documentation
- https://github.com/asterdex/api-docs/blob/master/V3(Recommended)/EN/aster-finance-futures-api-v3.md
- https://api.docs.extended.exchange/#order-book-stream
- https://docs.lighter.xyz/api/websocket
- https://docs.lighter.xyz/developers/robinhood-chain/overview
- https://docs.lighter.xyz/developers/integration-guides/market-data
- https://github.com/elliottech/lighter-python/blob/main/lighter/ws_client.py

## Presentation and lifecycle

`Price = bid + (ask-bid)/2`; `Spread = (ask-bid)/Price × 100`, independently within each venue. Prices use up to ten significant digits, spread four, Russian decimal separators, no grouping or fixed zero padding. The only preview text is `Price: 10 · Spread: 0,01%`. No selection means an empty preview. Pending, invalid, disconnected, crossed/locked, empty or stale data means `Price: — · Spread: —`; failure/stale values have an error style, not retained live numbers.

Data expires 15 seconds after its exchange event time (future tolerance 5 seconds). A separate first-message watchdog prevents a connected but silent stream from appearing live. Reconnect backs off 1/2/4/8/16/30 seconds and caps at 30 seconds. Switching instrument/deployment, hiding the page, closing the modal, logout/reset or changing authentication epoch disposes old subscriptions/timers; obsolete callbacks and queued reconnects cannot publish into a newer selection/session. Visibility resume starts fresh state. The existing authenticated status request detects server-side session expiry; WS frames themselves never authenticate/relogin.

CSP permits only the five explicit public WSS hosts plus existing same-origin requests. The backend continues using its existing Host/Origin/session/CSRF boundaries. Public streams carry no application session token. Existing risk notices, accounts-first setup, quote/frozen execution scope and execution authority are unchanged.

## Evidence boundaries

- All six real public endpoints were connected credential-free with metadata-resolved symbols/IDs and a localhost Origin; received snapshots are saved under `/opt/data/workspace/funding-qa/evidence/websocket-prices/research/public-ws-smoke.json`.
- `tests_fc/fixtures/public_ws_snapshots.json` retains those real public frames with the first three levels per side (no invented prices/timestamps). Replay uses their event time, not the current wall clock. These are protocol fixtures, not current quotes or a full-depth delta replay.
- Node tests exercise synthetic snapshots/deltas, deletions/gaps, compact formatting, authentication/selection fences, stale deadlines, keepalive and reconnect.
- `tests_fc/live_price_browser.py` uses real localhost HTTP authentication/catalog/quote plus Playwright-intercepted synthetic WebSocket frames for all six deployments. It proves actual browser message-driven updates and no `/price?` requests; screenshots are explicitly synthetic and contain empty credential inputs. It is not a live-exchange browser acceptance or a trading test.
- All other offline browser harnesses explicitly close every WebSocket route: HTTP route interception and the Python socket guard alone do **not** block Chromium WebSocket transport.
- No production/VPS change or Git publication is part of this work. Browser-side regional/Origin restrictions can differ for a deployed origin; connection failures render dashes and retry rather than substitute another venue or HTTP polling.
