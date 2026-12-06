# Последовательный независимый runtime

Операторская инструкция: [SIMPLE_LAUNCH_RU.md](SIMPLE_LAUNCH_RU.md).

## Новый публичный контракт

Браузер создаёт version=2 с `intent.stepwise`:

```json
{"mode":"DN_PRIVATE_INDEPENDENT_V1","total_target":"10.1","per_order_step":"0.1"}
```

Нет ручных комиссий, `max_steps`, после-комиссионного approval или sidecar для новой операции. `entry_cost_policy` в статусе сообщает `UNAVAILABLE / account_fees_not_requested`; нулевая ставка не выдумывается. Сохранённые старые конфигурации, `SERVER_ENTRY_COST_V1` и их immutable budgets не мигрируют. Они по-прежнему проверяются по собственному контракту. Для новых условий удаляется остановленная локальная операция и создаётся новый intent; старый intent остаётся tombstone.

Количество шагов выводится из общего объёма/размера заявки без бизнес-потолка 100. `QuantityPlan` хранит только total/step/count, валидирует шаг и последний остаток на обеих площадках, возвращает нужный индекс без построения списка. Plain-decimal строки и HTTP/body/frame размеры ограничены; план, не представимый длиной sequence платформы, отклоняется как ресурсный, не торговый лимит.

## Связанный путь

1. `live_ui/app.js:buildSimpleConfig` → авторизованный HTTP configure → `supervised.load_config` формирует взаимные `SessionSpec` с точными counter journal paths, identity/market и новым policy mode.
2. Launch требует exact true согласия на существующие позиции/ордера, проверяет регистрацию/API/credential identity. Не требует global-flat baseline и не читает account fees.
3. Авторизованный start атомарно передаёт backend полномочия. Request epoch и thread-local callback защищают незавершённые HTTP/KDF commits; execution epoch меняется только при Стоп/закрытии, не при logout/expiry/login.
4. `SignerSession.unlock_operation` и `Authority.arm_operation` выражают отсутствие deadline через `None`, без фиктивного большого timestamp. Vault handoff очищает родительский секрет и убирает только его bounded таймер, оставляя явный lock/close. Legacy unlock/arm API остаются bounded.
5. `StepwiseWorker` выполняет одну операцию через существующие `_submit`/`_observe` Worker. Полное исполнение доказывают точные status+trades, а не позиция аккаунта.
6. `SignerSession`/child удерживают deterministic client scope, side/quantity/kind, write-ahead reservation, строгую последовательность обоих grants, дочерний `StepwiseFillProof` и неизменяемость order/trade identity. Неполные/UNKNOWN исходы не освобождают историю для повтора.
7. `strategy_archive` атомарно перемещает остановленную группу `config.json`, legacy sidecar, `worker`, `signer-0/1`; recovery завершает перемещения до загрузки config. Manifest `blocked` сохраняется как историческое наблюдение, но не запрещает иной новый intent.
8. `operation_history.NonceHistory` хранит account/key high-water nonce, использованные client IDs и Lighter 48-bit mapping отдельно в `nonce-history/history.sqlite3`. При новой операции read-only импортируются flat/archived signer journals. Общая reservation commit предшествует локальной WAL: падение может потратить nonce без отправки, но не сделать его повторно доступным. Новые рабочие журналы не наследуют старые экономические budgets/UNKNOWN-locks. Архивные байты не переписываются.

## Цена, а не обещание ликвидности

`price_step` для новой политики использует правило `OWN_VENUE_OFFSET_V1`: favorable directional spread по исполнимым сторонам, затем собственный VWAP × 0,999 BUY / × 1,001 SELL. Tick/native precision и post-only остаются обязательными. После полного maker fill обновляется только встречный IOC; нового spread/after-cost ожидания нет. Перед подписью нет дополнительного приложения с freshness/deviation/paired-after-price/depth/notional gate, но scope/quantity/proof/native API поля проверяются.

`executable_depth` при неполном снимке считает VWAP только фактически видимого объёма и возвращает последнюю доступную цену IOC. Возвращаемый `visible_quantity` — не fill и не гарантированный объём; такой IOC может оказаться partial/UNKNOWN. Совсем пустой, crossed или нечисловой/неположительный стакан неприемлем. Цена IOC обязательна для реального API; это не незащищённый MARKET.

```text
BASELINE → доступные книги + directional spread
  ├─ спред не подходит → WAITING, отправок нет
  └─ сохранить child/цену → PRIMARY_READY
      → WAL PRIMARY_PENDING → один post-only LIMIT
      → полные exact status + неизменяемые trades
      → актуальная доступная counter цена → WAL HEDGE_PENDING → один IOC
      → полные exact status + trades
      ├─ ещё есть целевой объём → BASELINE
      └─ цель достигнута → COMPLETED_CONFIRMED (позиции остаются открытыми)

Partial maker → ждать полный maker (нет частичного autohedge).
Partial IOC → ATTENTION; UNKNOWN → UNKNOWN; нет слепого добора/повтора.
```

WS — только уведомление перечитать authoritative state. Токены/frames не публикуются в UI. Потеря WS не превращает ACK/позицию в fill. Нет auto cancel, reprice уже отправленной заявки, повторной отправки UNKNOWN, autoexit или flatten.

## Диагностика и проверка

Существующий узкий ACK-validation contract child+parent сохранён. Structured JSON stderr/UI содержит только stage/code и opaque task ref; SDK-тексты/credentials не сохраняются. Терминальное состояние SQLite записывается раньше best-effort логирования.

Сфокусированные регрессии: `test_independent_runtime.py`, `test_independent_http.py`. Они проходят реальные configure/check/launch/Worker и spawned real SDK adapters с синтетическим transport, запретом биржевой сети/fee readers; отдельные случаи проверяют старый archive → новый intent, UNKNOWN isolation, nonce/mapping continuity, unlimited authority, nonflat/open-order consent и logout/TTL/relogin. Legacy sequence/proof/diagnostic tests проверяются отдельно, не ослабляются ради нового UI.

Parent-run браузер:

```sh
MARKET_BROWSER_OUT=/absolute/evidence python -m tests_fc.independent_runtime_browser
```

Он использует реальные локальные UI/HTTP/auth/worker, синтетические keys/books/private transport: удалить старый UNKNOWN → создать новую стратегию обычной формой → launch с existing inventory/orders → logout при активном tick → повторный login → Стоп. Секретные поля пусты на screenshot; внешние HTTP/WS запрещены. Сам браузерный harness не подтверждает реальную биржевую торговлю, а наличие скрипта не означает, что он уже выполнен. Полный suite/browser/review выполняет родительская проверка отдельно. Deployment/VPS/real APIs не входят в локальную приёмку.
