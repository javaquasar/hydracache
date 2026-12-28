# Проверка тестировщика, этап A

**ПРИНЯТЬ этап A PLAN-021 (§6 и §17.1).** Проверено рабочее дерево на `e42af3fb6`. Все 13 файлов этапа совпали с `A/files.sha256` до и после прогонов. Все 12 команд завершились с кодом `0`. Всего выполнено 39 тестов с учётом повторов, падений и пропусков среди выбранных тестов нет.

| Команда | Коды выхода | Тестов по прогонам |
|---|---|---|
| `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan021_ --nocapture --test-threads=1` | `0 / 0 / 0` | `8 / 8 / 8` |
| `cargo +1.94.0 test --locked -p hydracache-client-plane-spike --bin hc2_java_interop_server -- plan021_ --nocapture --test-threads=1` | `0 / 0 / 0` | `1 / 1 / 1` |
| `cargo +1.94.0 test --locked -p hydracache-client-hc2 --lib --tests -- plan021_legacy_ --nocapture` | `0 / 0 / 0` | `1 / 1 / 1` |
| `mvn -o -B -ntp -Dmaven.repo.local="$T/m2" -f "$T/java-copy/sdks/java/pom.xml" -pl hydracache-client-hc2 -am "-DargLine=-Djava.io.tmpdir=$T/tmp" -Dsurefire.failIfNoSpecifiedTests=false "-Dtest=LegacyCasTest,GrpcChannelSetupTest" test` | `0 / 0 / 0` | `LegacyCasTest` — `1 / 1 / 1`, `GrpcChannelSetupTest` — `2 / 2 / 2` |

Сборки шли последовательно с заданными `CARGO_*`. `$T` — абсолютный путь к `A/tester/`. Maven использовал офлайн-кеш и копию проекта с 44 сверенными входными файлами. За каждый прогон Rust-фильтры исключали 301 тест сервера, 0 тестов peer и 18 тестов SDK.

| Критерий | Тест | Результат | Чего не хватает |
|---|---|---|---|
| Одиночный CAS с TTL, изоляция вкл. и выкл. | `plan021_legacy_cas_ttl_rejected_before_apply`, `plan021_legacy_cas_ttl_mismatch_also_rejected` | **PASS.** `Unsupported/Never`, значение `A`, остаток TTL 975 мс при совпадении. По одной мутации и событию от начального `PUT`, отказ ничего не добавил. | — |
| CAS в смешанном Batch, оба режима изоляции | `plan021_legacy_batch_cas_ttl_rejected_before_apply` | **PASS.** Первый `PUT` отсутствует, `A` и 975 мс сохранены, мутаций и событий по одному от начального `PUT`. | — |
| Чужой арендатор | `plan021_legacy_ttl_rejections_preserve_tenant_auth_audit_and_quota` | **PASS.** Одиночный CAS и Batch получили `Unauthorized/Never`. Тест сверил ровно одну запись `AuthFailure` на каждый ID, без расхода квоты. | Журнал выводит итог теста. Количество записей проверено его утверждением. |
| Нулевой CAS, старое округление 1 нс и распределённый отказ | `plan021_legacy_zero_cas_keeps_projection`, `plan021_legacy_rounded_zero_is_indistinguishable`, два распределённых теста | **PASS.** Старые байты и семантика нулевого CAS сохранены. Распределённый отказ одинаков при обеих настройках источника времени. | Живой chrony не проверялся. |
| Interop peer | `plan021_peer_rejects_legacy_ttl_without_events` | **PASS.** Два `Unsupported/Never`, в Store только `A`, в очереди одно событие от начального `PUT`. | TCP не запускался. |
| Rust и Java SDK, границы длительности | `plan021_legacy_cas_duration_rejected_before_send`, `LegacyCasTest` | **PASS.** Для 1 нс, 1 мс и 1 мс + 1 нс нет отправки у обычного и recovering-клиента, одиночно и в Batch. Ноль и обычный `PUT` работают по-прежнему. | — |
| Закрытие Java-канала при сбое открытия | `GrpcChannelSetupTest` | **PASS.** Сбои `newCall` и `start` сохраняют причину и вызывают один `shutdownNow()`. | — |
| COMPAT, исходное воспроизведение и отрицательные контроли | `docs/COMPAT.md`, первичные журналы разработчика | **PASS.** Ограничение старых SDK описано. Журналы фиксируют падения на частичном Batch и при подмене `Unsupported` на `InvalidRequest`. | Отрицательные контроли проверены по журналам без повторного запуска. |

**НЕ ПРОВЕРЕНО локально:** TCP/mTLS закрыт в песочнице. Сетевые прогоны Claude завершились с кодом `0` и не входят в 39 локальных тестов. [Журнал Claude](claude-2/exits.log)

[Команды и журналы в A/tester](tester)
