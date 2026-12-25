# Личный кабинет: предложение для первого релиза

[Интерактивный макет с демонстрационными данными](../previews/account-portfolio.html).
Кабинет должен работать без выбранной или запущенной стратегии. Источник позиций — биржа, а не локальный журнал исполнения.

## Откуда брать данные

| Площадка | Источник позиций | Источник средств и ограничения |
|---|---|---|
| Hyperliquid Native | `POST https://api.hyperliquid.xyz/info`, `type=clearinghouseState`, `user` — адрес владельца, `dex=""`. `assetPositions[].position`: `coin`, подписанный `szi`, `entryPx`, `unrealizedPnl`, `liquidationPx`, `leverage`, `marginUsed`. | Для раздельного perp-аккаунта: `marginSummary.accountValue`, `withdrawable` (доступно к выводу). Сначала определить `userAbstraction`; общий баланс не приписывать каждой позиции. |
| Entropy `io` | Тот же запрос с `dex="io"`. Позиции относятся к контрактам `io:*`; отображать исходное имя контракта, подпись HIP-3 и отдельный бренд. | В раздельном режиме — состояние этой DEX. В unified/portfolio-margin существующий код читает `spotClearinghouseState.balances` для общего USDC-баланса. Это остаток USDC, не обязательно полная стоимость кошелька. Один адрес в общей области обеспечения — одна запись баланса, при двух независимых списках позиций. |
| Lighter Core и RH | `GET /api/v1/account?by=index&value=<index>&active_only=false` на `mainnet.zklighter.elliot.ai` или `api.rh.lighter.xyz`. Проверить `code` и точное совпадение `account_index`. В `positions[]`: `market_id`, `symbol`, `sign × position`, `avg_entry_price`, `position_value`, `liquidation_price`, `unrealized_pnl`, `margin_mode`. | `available_balance`, `collateral`, `total_asset_value`, `cross_asset_value`. Отдельные развертывания, в том числе при одинаковом индексе. Сопоставить `total_asset_value` с equity интерфейса в режиме данного аккаунта; исторический `collateral` не выдавать за equity. |
| EVEDEX | По API-ключу: `GET /api/user/me` для проверки аккаунта, `GET /api/position` на `trading-api.evedex.com`. `list[]`: `user`, `instrument`, `side`, `quantity`, `avgPrice`, `leverage`, `unRealizedPnL`, `maintenanceMargin`. Читать все инструменты, независимо от списка, разрешённого для торговых стратегий. | `GET /api/user/balance` возвращает `currency`, `balance`, `balanceUSD`; `GET /api/market/available-balance` — `availableBalance`, `currency` и `updatedAt`. Это разные величины. Опционально `/api/user/balance/chart` — биржевой ряд `marginBalance`, не замена локальному синхронному ряду. У позиции есть `bankruptcyPrice`, это **не цена ликвидации**. |

У Hyperliquid/Entropy и Lighter достаточно публичного адреса/индекса из подключения. У EVEDEX запрос выполняет backend через изолированный read-only путь; для самих GET не нужна подпись OCT. Кабинету не выдавать метод `submit` и не передавать браузеру API-ключ. В основном рабочем каталоге уже есть локальный EVEDEX-адаптер; он пока не входит в базовый коммит этой ветки.

## Смысл цифр

- Одна строка позиции = площадка, аккаунт, точный контракт и, при необходимости, сторона. Не объединять по одному тикеру; не считать позиции разных кошельков дублями. Учитывать ручные операции и позиции вне стратегий.
- Строка сразу показывает площадку и направление. В деталях — цена маркировки (не последней сделки), номинал, плечо, режим и использованная маржа, время получения. Если API не отдаёт mark в позиции — читать публичные метаданные того же контракта либо оставлять «—».
- Для каждого денежного значения хранить валюту, основание (`equity`, `wallet_balance`, `collateral`, `available` и т. п.), область обеспечения и время. В первой версии цель — капитал **торговых аккаунтов**, не оценка всех активов кошелька. Итог USD считать только для сопоставимых, оценённых сумм; показывать покрытие и базовые валюты. Сверить смысл полей с экраном конкретной биржи перед включением в итог. Не прибавлять unrealized PnL к величине, в которую он уже включён.
- Не смешивать «доступно к выводу» и «доступно для торговли» в один итог. В деталях подписывать показатель так, как его определяет биржа.

## Локальная история и отказы

- Использовать каталог подключений, включая аккаунты без стратегий. Уже есть `_history_accounts()` и `account-history.sqlite3` (`funding_collector/account_history.py`): сейчас снимки по команде, для HL/Lighter и с разными основаниями. Сохранить старые записи и API истории; не дорисовывать из старого collateral график капитала.
- Предлагаемый ритм: позиции каждые 15 секунд при открытой вкладке, снимки балансов раз в 5 минут, пока локальный backend работает, независимо от браузера. Ограничить срок снимков/агрегировать старые точки, не опрашивать один аккаунт одновременно несколькими вкладками. Таймауты по площадке, backoff при `429`.
- Для графика: 24 часа / 7 / 30 дней, все счета или один. Начало и конец периода сравнимы только при одинаковом наборе счетов, валют и методике; ввод/вывод входит в изменение капитала, это не доходность. При сне Mac, ошибке API или смене состава — разрыв/отметка, а не падение графика до нуля.
- При ошибке одного аккаунта остальные обновляются. Для него оставить последний успешный снимок с временем и флагом «устарело». Подтверждённое отсутствие позиций, ошибка чтения и отсутствие подключения — три разных состояния.

## Источники

- [Hyperliquid: perpetuals info endpoint](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals); существующие `live_hyperliquid.py`, `live_entropy.py`, `account_history.py`.
- [Lighter: схема аккаунта](https://github.com/elliottech/lighter-python/blob/main/lighter/models/detailed_account.py), [схема позиции](https://github.com/elliottech/lighter-python/blob/main/lighter/models/account_position.py); поля также проверены в установленном SDK контейнера.
- [EVEDEX: OpenAPI биржи](https://exchange-api.evedex.com/api/openapi.json), [персональные данные API](https://docs.evedex.com/developers/developers/personalized_user_data.md).
