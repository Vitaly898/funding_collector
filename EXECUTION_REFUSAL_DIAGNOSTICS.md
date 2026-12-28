# Диагностика отказа исполнения

Технический JSON задачи содержит необязательное `failure: {stage, code}`.
Новые отказы сохраняют ATTENTION и существующий журнал; старые записи не
дополняются придуманной причиной. Диагностика не разрешает повторную отправку.

Родитель пишет JSON-строки через logger `funding_collector.execution`.
В CLI `live_web serve` настраивается только этот logger: INFO для нормальных
переходов, WARNING для отказов, JSON без префикса в stderr. Root/SDK logger
не настраиваются; импорт модуля не добавляет handlers. Без CLI-настройки
WARNING также доступны через стандартный Python fallback.
На текущем VPS с контейнером `funding-live-web` оператор читает журнал без
изменения сервиса (для Docker используются права sudo):

```sh
sudo docker logs --since 30m --timestamps --tail 200 funding-live-web
```

Для наблюдения новых событий без перезапуска контейнера:

```sh
sudo docker logs --follow --since 1m --timestamps funding-live-web
```

Выход из просмотра — Ctrl+C; контейнер и worker эта команда не останавливает.

События `signer_submit_refused` и `worker_terminal` содержат только timestamp,
event, stage, reason_code, method, deployment, task_ref, step. `task_ref` — SHA-256
точного ID задачи, не исходное имя; signer использует `spec.stepwise.intent_id`,
если известен, с тем же SHA-256, что worker_terminal; иначе null.
Никаких account, API key,
паролей, токенов, конфигураций, SDK response, signature, exception message или
traceback. Вывод SDK в дочернем процессе остаётся отключённым.

`nonce_request` отличает запрос nonce от `after_nonce_authority` и `reservation`.
Также различаются client_mapping, stream_tracking, amount_encoding,
initial_snapshot, account_fees, adapter_submit и rpc_transport.
Код `pricegate_refused` означает отказ свежего ценового ограничения, в том числе
при движении собственного VWAP; он НЕ доказывает нехватку покрытия комиссий.
Известные внутренние сообщения сопоставляются только целиком и только для
точного типа Reject; неизвестные ошибки получают `unclassified`.
Этап — место наблюдения ошибки, НЕ гарантия отсутствия durable reservation
или ордера. Native sign/send после reservation по-прежнему возвращает UNKNOWN
при исключении. ACK_ONLY не подтверждает fill.

Это ограниченная диагностика, не общий audit-log. Дополнительные события:
`preflight_started`, `preflight_succeeded`, `preflight_refused`, `launch_accepted`,
`start_refused`, `worker_started`, `worker_finished`, `worker_failed`,
`execution_revoked` (явный stop либо TTL/revocation). Они содержат те же поля,
но method/task_ref/step равны null, deployment — unavailable, stage — фиксированный
preflight/launch/worker_runtime/revocation, reason_code — фиксированный токен.
Опрос status и каждый рабочий tick не логируются. `worker_failed` с
worker_runtime/operation_refused помогает и для legacy worker без изменения журнала.
`book_stale`, `authority_expired`, `api_refused` классифицируют только известные
внутренние литералы. Некорректный RPC, timeout/inactive/EOF дают rpc_transport;
невалидные ответы — rpc_unavailable, без доверия дополнительным полям.
У старого инцидента исходное исключение потеряно, его причину это изменение
ретроспективно не восстанавливает и базовый торговый баг не исправляет.

## Наблюдение после ACK

Для `order_status` и `fills` дочерний signer теперь передаёт тот же точный
failure-envelope `{ok: false, failure: {stage, code}}`. Родитель принимает только
разрешённые токены и точную форму; дополнительные/неизвестные поля либо
некорректный нормализованный read-result закрывают сессию с
`rpc_transport/rpc_unavailable`. Успешный submit по-прежнему проверяется прежним
ACK-контрактом: ACK_ONLY не становится fill. Read-only allowlist не расширен.

Этапы наблюдения:

- `order_status_request`, `fills_request` — соответствующий вызов адаптера;
- `order_status_validation`, `fills_validation` — проверка/нормализация данных;
- `status_proof_validation`, `fill_proof_validation` — child-owned доказательства
  и их инвалидирование;
- `lighter_active_orders`, `lighter_inactive_orders`, `lighter_trade_history` —
  конкретная существующая REST-read граница Lighter, включая SDK parsing;
- `order_observation` — оставшаяся граница наблюдения;
- `worker_runtime` — безопасный fallback для остальных пойманных ошибок worker.

Вложенный точный этап сохраняется при прохождении RPC и Worker. У задачи и её
текущего child сохраняется `failure`; `PRIMARY_PENDING`/`HEDGE_PENDING` сохраняют
контекст ноги, а не утверждают её фактический биржевой результат. Сначала
сохраняется durable ATTENTION, затем best-effort вычисляются метаданные и лог.
Ни сбой logger, ни недоступные correlation/deployment-метаданные не отменяют save.

`signer_observation_refused` и `worker_terminal` используют прежнюю ограниченную
JSON-форму. `method` — order_status/fills для известного read, submit для известной
submit-границы, иначе null. Точный внутренний Reject может дать
`observation_identity_refused`, `observation_history_refused` или
`observation_proof_refused`; неизвестные SDK/transport/parser exceptions дают
только фиксированный stage и `unclassified`. Текст, repr, имя произвольного класса,
SDK body и удалённые error messages не публикуются; HTTP-status не добавляется.
Для временного сбоя чтения статус и исполнения проверяются повторно по исходному
ID; запрос на создание ордера таким способом не повторяется. `read_retry_scheduled`
и `read_recovered` связываются по `task_ref`, ноге (`phase`) и `step`. В них есть
`stage`, `reason_code`, число попыток `attempts`, а при ожидании — `retry_in_seconds`.
Для EVEDEX `ack_lookup_pending` означает HTTP 404 с `order_not_found_error` по
уже подтверждённой заявке; это не подтверждение её отмены. Ошибки 429 дают паузу
15/30/60 с, временные сетевые ошибки и 5xx — 5/10 с. Последняя задержка действует
до успешного чтения или остановки. `order_status_validation` указывает на проверку
полученных полей, а не на транспорт. Противоречивые данные не разрешают сделку.

`public_book_rest_failed` и `public_book_rest_recovered` показывают потерю и
восстановление REST-стакана по площадке и рынку. Если для входа уже подтверждено
исполнение, а встречный стакан недоступен, `hedge_book_retry` в журнале шага
означает ожидание данных при открытом остатке.

Инцидент `dn-4e1ba286-8832-475e-af2f-9b811e2351dc`: по сообщению оператора NATGAS
на Core куплен в количестве 10, на RH заявок не было; затем оператор вручную
закрыл Core-позицию и сообщил об отсутствии открытых заявок. Пустой локальный
fill-journal не доказывает отсутствия исполнения. Исходная ошибка чтения/сверки
неизвестна: новые diagnostics не восстанавливают её задним числом, не исправляют
подтверждённую причину торгового инцидента и не меняют старый ATTENTION-журнал.

Offline acceptance включает настоящий spawned SignerSession после ACK через
StepwiseWorker, durable SQLite state, существующую LiveService-проекцию и JSON
stderr; отдельно — установленные Lighter OrderApi active/inactive/trades с
подменённым HTTP transport/deserializer и NATGAS synthetic metadata. Это не
приёмка биржи и не browser acceptance. Последняя проверяется отдельно родителем
через обычный HTTP/UI, без обхода технического JSON интерфейса.
