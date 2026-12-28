# PLAN-019 · этап 2

Ветка `docs/0.75-od7-latency-budget`. HEAD `a8bb622f94c7d067e295bfaba7e06b3f0a99799c`. Рабочая сборка использовала Rust и Cargo 1.94.0, Windows x86_64-pc-windows-msvc и существующий `target`. Подготовка и исходный статус записаны в [00-preparation.log](00-preparation.log).

## Изменения

- `crates/hydracache-cluster-raft/src/{read_index,put_epoch_probe,lib}.rs`. `begin_initial_put_read_index` связывает регистрацию с эпохой исходного маршрута до `drain_ready`. `finish_read_indexes` записывает свидетельство смены только эпохи на один шаг. `complete_initial_put` выдаёт потребляемое разрешение, `RaftReadIndexRefresh::begin` проверяет ожидаемые полномочия, контекст и ограничения занятости под mutex.
- `crates/hydracache-server/src/{imap_hc2_route,imap_owner_read,imap_value_plane}.rs`. `execute_direct_put` выделяет подходящий прямой PUT. `direct_put_refresh_epoch` проверяет доступ, scope, ключ, партицию, размещение и поколения перед второй выдачей и под `with_value_write_fence`. `request_initial_put_read_index` использует один абсолютный срок и выполняет максимум две попытки. `write_inner` использует свежий proof для подготовки и сохраняет строгую проверку перед подтверждением.
- `crates/hydracache-server/src/{imap_owner_read_m3,imap_put_path}.rs` и `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs`. Трасса фиксирует пределы каждой попытки, исходные и снятые полномочия, связь контекстов и proof, использованный в PUT. `validate_owner`, `validate_server`, `validate_put_path`, `validate_reply` и `reconcile` проверяют связность и единственность решения. В [m3-trace-examples.json](m3-trace-examples.json) сохранены синтетические примеры.
- `crates/hydracache-server/src/{imap_owner_read_initial_put_tests,imap_put_probe_tests,imap_put_route_fixture,imap_put_route_tests,imap_value_epoch_reply_tests,imap_value_journal}.rs`. Общая тестовая инфраструктура открыта обычной сборке. Регрессии работают на виртуальном времени и управляемой доставке сообщений Raft.

## Изменённые ожидания

В `plan007_original_route_is_preserved_when_unarmed_explicit_forwarded_or_scoped` сценарий `(Origin::Unarmed, false)` перенесён в положительный `plan019_direct_refresh`, как предусмотрено разделом 5. Для явного, пересланного и scoped маршрутов сохранён отказ. В старых тестах трассы добавлены численные поля и привязка proof к контексту, требуемые новой схемой записи. Проверяемые результаты этих тестов сохранены.

## Доказательства

| K | Результат | Доказательство |
|---|---|---|
| K1 | PASS | D−1, D и D+1 для прямого и пересланного PUT. Дополнительные бюджеты HC/2 в диагностической сборке. [Целевые тесты](final-stage1-trace.log) |
| K2 | PASS | Истечение после установки даёт неоднозначность. Истечение до установки сохраняет исходную запись. Проверены GET, события и обе копии. [Обычная сборка](final-server-plan019.log), [диагностическая сборка](final-stage1-trace.log) |
| K3 | PASS | Точный сертификат после смены эпохи, неверный ACK и смена term дают отказ. [Обычная сборка](final-stage1-exclusions.log), [диагностическая сборка](final-server-trace-existing.log) |
| K4 | PASS в целевых прогонах | 21 тест `epoch_reply`, 15 тестов ACK, срока, операций и bulk, а также проверки исключённых маршрутов. Полный `--lib` и интеграционные прогоны из списка ниже — **НЕ ПРОВЕРЕНО**. [Тесты исключений](final-stage1-exclusions.log), [маршруты](final-server-route.log) |
| K5 | PASS | На исходном продукте `plan019_direct_refresh` остановился на отказе перед второй выдачей, exit 101. После исправления лидер и фолловер используют два разных контекста и по одному эффекту. [Исходное падение](01-before-fix.log), [обычная сборка](final-server-route.log), [полномочия и снятие](final-server-trace-focus.log) |
| K6 | PASS | Проверены скачок эпохи, переполнение, сопутствующие изменения полномочий, отсутствие свидетельства, повтор контекста и повторное ограждение при выдаче. [Raft](final-raft-lib.log), [ожидания сервера](final-server-initial.log) |
| K7 | PASS | Проверены доступ, роли, порядок резервов, поколения, scope, партиция и совместимость состава. Явный, пересланный, scoped, TTL, CAS и bulk маршруты сохранили одну попытку. [Обычные маршруты](final-server-route.log), [отзыв доступа](final-server-trace-focus.log) |
| K8 | PASS | Проверены оба поздних ответа, исходный срок при получении proof и при решении после установки, отмена и повторная доступность 256 слотов. [Первоначальное ожидание](final-server-initial.log), [маршруты](final-server-route.log) |
| K9 | **НЕ ПРОВЕРЕНО** | Модуль валидатора доступен на Linux. Windows проверил форматирование исходника. Результат выполнения должен подтвердиться на Linux. |
| K10 | **НЕ ПРОВЕРЕНО** | Итоговая проверка этапа ждёт Linux и перечисленных прогонов. Применимость обоих diff и неизменность базы проверены. [Проверка diff](patch-verification.log) |

## Команды и независимая проверка

[Команды первого прогона и коды](commands.log), [итоговые команды и коды](final-commands.log), [исходная регрессия](01-before-fix.log). `stage2.patch` применяется поверх принятого `stage1.patch`, `combined.patch` применяется поверх указанного HEAD. Проверка применения выполнялась на копиях файлов. Идентификаторы diff записаны в [patch-verification.log](patch-verification.log).

Для воспроизведения исходного дефекта на отдельной копии указанного HEAD применить [02-regression.patch](02-regression.patch) и повторить команду из лога исходного падения. На принятом diff повторить команды из `final-commands.log`. В обычной сборке сверить два контекста, исходную эпоху и единственный эффект на обеих ролях. В сборке с трассой сверить `ChannelClosed`, `AuthorityChanged`, равные term, leader и configuration_index и шаг эпохи на единицу.

**НЕ ПРОВЕРЕНО** в песочнице Windows

- Полный `--lib` сервера с `od7-read-trace` и без него.
- Интеграции `imap_read_barrier_075`, `imap_partition_topology_075` и `reconnect_repair`.
- Linux-валидатор M3 и Linux-clippy.

На Linux с Rust 1.94.0 и подготовленным кэшем выполнить команду раздела 6 с отдельным Linux target.

```bash
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
```

В выборке должны присутствовать все три теста `plan019_` валидатора. Корректная одиночная история и связанная пара должны дать `complete=true`. Отказ запуска второй попытки, timeout и отмена должны согласоваться с решением и ответом SDK. Для доставленного на сроке proof должен сохраниться `completed` в ReadIndex и `DeadlineExceeded / Never` в ответе. Пропущенные, переставленные и лишние строки, неверные эпоха, владелец, контекст или исход должны дать `complete=false`. Повтор контекста первой попытки у другого вызова должен дать `repeated_raft_context`. Прежние отрицательные тесты и проверки остановки писателей также должны пройти.

Вторая попытка удерживает `lane.writer` до завершения ожидания. Влияние на передачу владельца и ремонт не измерялось. Длительный M3 и квалификация выпуска остаются за пределами этого этапа.

## Итоги Windows

| Проверка | Результат |
|---|---|
| Raft `--lib` без трассы и с трассой | 56 и 72 прошли |
| Raft `read_index_075` и `plan006_put` без трассы и с трассой | 16 и 35 прошли |
| Сервер `initial_put_read_index_tests::`, `route_tests::`, `plan019_` без трассы | 8, 11 и 10 прошли |
| Сервер с трассой, целевая выборка этапа и существующие `plan0NN_` | 25 и 47 прошли |
| Повтор этапа 1 `epoch_reply`, `plan010_/011_/012_/019_`, проверки исключений | 21, 23 и 15 прошли |
| `check --all-targets` и `fmt --check` | Оба пакета, exit 0 |
| Raft `clippy --all-targets --all-features -- -D warnings` | Exit 0 при офлайн-повторе с временной копией кэша. Исходная команда остановилась на записи `fail-0.5.1` в каталог Cargo только для чтения. [Повтор](final-clippy-raft.log) |
| Сервер `clippy --all-targets --all-features -- -D warnings` | Exit 101 на `src/hc2_p3.rs`. Дополнительный диагностический прогон с `-A dead_code` дошёл до известных замечаний в `tests/support/imap_m3.rs` и `tests/hc2_daemon_process.rs`. В изменённых файлах итоговых замечаний нет. [Строгий запуск](final-clippy-server.log), [диагностика](final-clippy-server-diagnostic.log) |

В итоговых выборках тестов нет падений, игнорированных тестов или пустых фильтров. Сохранены промежуточные ошибки компиляции после извлечения общей фикстуры и замечание к тестовому срезу. Они устранены до итоговых прогонов.
