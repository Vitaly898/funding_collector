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
