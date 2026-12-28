# Проверки Windows

В начале каждого журнала приведена фактически выполненная команда. Числа включают повторы между выборками.

| Выборка | Exit | Passed / failed / ignored | Журнал |
|---|---:|---|---|
| Новый серверный тест трассы | 0 | 1/0/0 | [03c-server-new-traces.log](03c-server-new-traces.log) |
| A1, повтор журнала | 0 | 1/0/0 | [04-a-replay-default.log](04-a-replay-default.log) |
| A, сервер без трассы | 0 | 33/0/0 | [05-a-server-default.log](05-a-server-default.log) |
| A, сервер с трассой | 0 | 77/0/0 | [06-a-server-trace.log](06-a-server-trace.log) |
| A, Raft без трассы | 0 | 18/0/0 | [07-a-raft-default.log](07-a-raft-default.log) |
| A, Raft с трассой | 0 | 19/0/0 | [08-a-raft-trace.log](08-a-raft-trace.log) |
| A, sled и восстановление | 0 | 4/0/0 + 3/0/0 + 4/0/0 | [09-a-raft-sled.log](09-a-raft-sled.log) |
| B1, Raft без трассы | 0 | 24/0/0 | [10-b1-raft-default.log](10-b1-raft-default.log) |
| B1, Raft с трассой | 0 | 25/0/0 | [11-b1-raft-trace.log](11-b1-raft-trace.log) |
| B1, API Raft без трассы | 0 | 5/0/0 + 2/0/0 + 11/0/0 | [12-b1-raft-api-default.log](12-b1-raft-api-default.log) |
| B1, API Raft с трассой | 0 | 18/0/0 + 2/0/0 + 17/0/0 | [13-b1-raft-api-trace.log](13-b1-raft-api-trace.log) |
| B2, оба маршрута и дедлайн ingress | 0 | 3/0/0 | [14-b2-routes.log](14-b2-routes.log) |
| B2, сервер без трассы | 0 | 63/0/0 | [15-b2-server-default.log](15-b2-server-default.log) |
| B2, сервер с трассой | 0 | 59/0/0 | [16-b2-server-trace.log](16-b2-server-trace.log) |
| Регрессии PLAN-005–018 | 0 | 101/0/0 | [17-b2-regressions.log](17-b2-regressions.log) |
| Старый модуль в офлайн-обёртке Windows | 101 | 0/1/0 | [25-windows-validator-red.log](25-windows-validator-red.log) |
| Check всех целей без трассы | 0 | — | [30-final-check-default.log](30-final-check-default.log) |
| Check всех целей с трассой | 0 | — | [31-final-check-trace.log](31-final-check-trace.log) |
| Clippy Raft, все возможности | 0 | — | [32-final-clippy-raft.log](32-final-clippy-raft.log) |
| Clippy сервера, все возможности | 0 | — | [33-final-clippy-server.log](33-final-clippy-server.log) |
| Итоговый офлайн-валидатор Windows | 0 | 19/0/0 | [35-final-validator-smoke.log](35-final-validator-smoke.log) |
| Clippy офлайн-валидатора Windows | 0 | — | [36-final-validator-clippy-smoke.log](36-final-validator-clippy-smoke.log) |
| Форматирование в режиме проверки | 0 | — | [37-final-fmt.log](37-final-fmt.log) |
| PLAN-022/024/026, сервер без трассы | 0 | 88/0/0 | [40-plan022-024-026-default.log](40-plan022-024-026-default.log) |
| PLAN-022/024/026, сервер с трассой | 0 | 89/0/0 | [41-plan022-024-026-trace.log](41-plan022-024-026-trace.log) |
