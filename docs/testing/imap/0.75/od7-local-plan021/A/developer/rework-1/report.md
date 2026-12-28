# PLAN-021 A · доработка по ревью

Рабочее дерево на HEAD `e42af3fb6`. Команды выполнялись из корня проекта. Существующие исходники и журналы этапа служили основанием для доработки.

## Изменения

| Файл | Функции и результат |
|---|---|
| `crates/hydracache-server/src/hc2.rs` | `dispatch_invocation_async` и `local_operation_has_legacy_cas_ttl` проверяют привязку клиента к tenant перед отказом по TTL одиночного CAS или всего пакета. Чужой tenant получает верхнеуровневый `Unauthorized/Never` с одним `AuditEvent::AuthFailure` на correlation ID. Свой tenant получает `Unsupported/Never` до диспетчеризации записи и первого элемента пакета. `plan021_legacy_ttl_rejections_preserve_tenant_auth_audit_and_quota` проверяет ответы, аудит, расход квоты и события обоих tenant. `plan021_legacy_cas_ttl_mismatch_also_rejected` проверяет отсутствие событий после CAS с несовпадающим expected. |
| `crates/hydracache-client-transport-axum/src/backend.rs` | `ClientSurfaceDispatcher::validate_verified_tenant` использует общую проверку идентичности и аудит с тем же маршрутом, correlation ID и профилированием. `admit` использует этот же метод и учитывает dispatch только после успешной проверки. Ранний отказ HC/2 обращается только к проверке tenant. |
| `crates/hydracache-client-plane-spike/src/bin/hc2_java_interop_server.rs` | `plan021_peer_rejects_legacy_ttl_without_events` сравнивает полный набор ответов по ID 2, 4 и 5. Повторный ответ с тем же ID вызывает отдельную ошибку. |
| `crates/hydracache-client-hc2/tests/reconnect_repair.rs` | `ScriptedAdapter::connect` сохраняет отправленные операции. `plan021_legacy_cas_duration_rejected_before_send` сверяет тип операции, ключ, expected, replacement и TTL отправленных CAS при `None` и `Some(Duration::ZERO)`, в том числе внутри пакета, для двух вариантов клиента. |
| `sdks/java/hydracache-client-hc2/src/main/java/io/hydracache/client/hc2/internal/GrpcHydraCacheClient.java` | `connect` сохраняет канал до успешного возврата конструктора и вызывает `shutdownNow()` при сбое конструктора. Конструктор останавливает исполнитель дедлайнов, если открытие потока выбросило исключение. |
| `sdks/java/hydracache-client-hc2/src/test/java/io/hydracache/client/hc2/internal/GrpcChannelSetupTest.java` | `closesChannelWhenStreamSetupThrows` проверяет исключения из `newCall` и `ClientCall.start`, исходную причину, `UNAVAILABLE/NEVER`, один вызов `shutdownNow()` и завершение рабочего потока канала. |
| `sdks/java/hydracache-client-hc2/src/test/java/io/hydracache/client/hc2/LegacyCasTest.java` | `plan021RejectsPositiveDurationBeforeSend` сверяет protobuf одиночного CAS и полного пакета для `null` и `Duration.ZERO` у обычного и recovering-клиента. Expected и replacement различаются. |

## Команды и результаты

В таблицах `cargo` означает `cargo +1.94.0`. Установлены `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0` и `CARGO_BUILD_JOBS=4`. Сборки выполнялись последовательно.

В таблицах `Maven` означает `mvn -o -B -ntp -Dmaven.repo.local=target/plan021-maven-cache -f sdks/java/pom.xml -pl hydracache-client-hc2 -am "-DargLine=-Djava.io.tmpdir=$javaTmp" -Dsurefire.failIfNoSpecifiedTests=false`. Значение `$javaTmp` получено через `(Resolve-Path target/plan021-java-tmp).Path`.

| Команда | Выход | Тесты и результат |
|---|---:|---|
| `cargo test --locked -p hydracache-server --lib -- plan021_legacy_ttl_rejections_preserve_tenant_auth_audit_and_quota --nocapture --test-threads=1` до исправления | 101 | 1 упал. Оба ответа были `Unsupported/Never`, ожидался `Unauthorized/Never`. [Журнал](red-tenant.log) |
| `Maven -Dtest=GrpcChannelSetupTest test` до исправления | 1 | 2 упали. В каждой точке сбоя ожидался один вызов `shutdownNow()`, получено 0. [Журнал](red-channel.log) |
| `cargo test --locked -p hydracache-server --lib -- plan021_ --nocapture --test-threads=1` | 0 | 8 прошли. [Журнал](green-plan021-server.log) |
| `cargo test --locked -p hydracache-client-plane-spike --bin hc2_java_interop_server -- plan021_ --nocapture --test-threads=1` | 0 | 1 прошёл. [Журнал](green-plan021-peer.log) |
| `cargo test --locked -p hydracache-server --lib -- hc2::tests:: hc2::bulk:: --test-threads=1 --skip real_socket_requires_mtls_dispatches_pushes_and_drains_to_zero` | 0 | 22 прошли. [Журнал](green-hc2.log) |
| `cargo test --locked -p hydracache-client-transport-axum --lib --test client_surface_conformance --test native_semantic_concurrency_074 --test retention_bounds_071` | 0 | 44 прошли, 2 проигнорированы по атрибуту. В том числе привязка tenant, однократный аудит и конкурентная изоляция. [Журнал](green-transport.log) |
| `cargo test --locked -p hydracache-client-hc2 --lib --test reconnect_repair` | 0 | 10 библиотечных и 6 интеграционных тестов прошли. [Журнал](green-rust-sdk.log) |
| `Maven -Dtest=LegacyCasTest,GrpcChannelSetupTest test` | 0 | 3 прошли. [Журнал](green-java.log) |
| `cargo check --locked -p hydracache-server -p hydracache-client-transport-axum -p hydracache-client-plane-spike -p hydracache-client-hc2 --all-targets` | 0 | Проверка компиляции четырёх пакетов. [Журнал](check-all-targets.log) |
| `cargo fmt -p hydracache-server -p hydracache-client-transport-axum -p hydracache-client-plane-spike -p hydracache-client-hc2 -- --check` | 0 | Форматирование четырёх пакетов. [Журнал](fmt.log) |
| `git diff --check` | 0 | Пробельная проверка рабочего diff. [Журнал](diff-check.log) |

Форматирование четырёх изменённых исходников выполнено командой `rustfmt +1.94.0 --edition 2021 --config skip_children=true crates/hydracache-server/src/hc2.rs crates/hydracache-client-transport-axum/src/backend.rs crates/hydracache-client-plane-spike/src/bin/hc2_java_interop_server.rs crates/hydracache-client-hc2/tests/reconnect_repair.rs`, выход 0.

Мутации применялись по одной. Каждый журнал содержит точную команду и изменение, выход теста и SHA-256 восстановленного исходника. Первый запуск оболочки прервался на диагностике Cargo в stderr с кодом 1 до теста. Файл был восстановлен, прогон повторён. [Журнал прерванного запуска](mutant-runner-interrupted.log)

| Тест и порча | Выход | Что обнаружено |
|---|---:|---|
| Проверка привязки tenant на коде до P1 | 101 | 1 упал. Отказ по TTL опередил проверку для одиночного CAS и пакета. [Журнал](red-tenant.log) |
| Peer без отправки ответа на контрольный PUT | 101 | 1 упал. В наборе ответов отсутствует correlation ID 2. [Журнал](mutant-peer-missing-put.log) |
| Peer присваивает ответу Batch ID одиночного CAS | 101 | 1 упал. Повторный ответ для correlation ID 4 обнаружен при чтении кадров. [Журнал](mutant-peer-duplicate-id.log) |
| Rust SDK отправляет ненулевой TTL одиночного CAS | 101 | 1 упал. В пойманном запросе указан TTL 1 мс вместо 0. [Журнал](mutant-rust-single.log) |
| Rust SDK берёт expected как replacement вложенного CAS | 101 | 1 упал. В пойманном Batch значение replacement стало `A` вместо `B`. [Журнал](mutant-rust-batch.log) |
| Java SDK берёт expected как replacement одиночного CAS | 1 | 1 упал на сравнении protobuf одиночного CAS. [Журнал](mutant-java-single.log) |
| Java SDK отправляет ненулевой TTL вложенного CAS | 1 | 1 упал на сравнении protobuf Batch. [Журнал](mutant-java-batch.log) |
| Java `connect` вызывает только `shutdown()` при исключении в конструкторе | 1 | 2 упали на проверке принудительного закрытия из разных точек сбоя. [Журнал](mutant-java-channel.log) |
| Локальная проверка публикует событие для отклонённого CAS с несовпадающим expected | 101 | 1 упал на счётчике событий. Получено одно событие при нуле ожидаемых. [Журнал](mutant-server-mismatch-event.log) |

После восстановления исходников серверный `plan021_` повторно прошёл 8 тестов, peer — 1 тест. Повторены те же команды с отключённым `--nocapture`. Фокусный запуск Rust SDK `cargo test --locked -p hydracache-client-hc2 --test reconnect_repair -- plan021_legacy_` прошёл 1 тест. Повторный запуск `Maven -Dtest=LegacyCasTest,GrpcChannelSetupTest test` прошёл 3 теста. Все четыре прогона завершились с кодом 0. [Сервер](restored-plan021-server.log), [peer](restored-plan021-peer.log), [Rust SDK](restored-rust-sdk.log), [Java SDK](restored-java.log)

Полный `cargo check --locked --offline --all-targets`, повторный `cargo fmt` для четырёх пакетов и повторный `git diff --check` завершились с кодом 0. Эти команды не запускают тесты. [Workspace](check-workspace-all-targets.log), [форматирование](final-fmt.log), [diff](final-diff-check.log)

## Бинарники для Claude

| Команда | Выход | Файл и SHA-256 |
|---|---:|---|
| `cargo build --locked -p hydracache-client-plane-spike --bin hc2_java_interop_server` | 0 | `target/debug/hc2_java_interop_server.exe` · `57200f931ecd5704c444b1be23bc3a077d409b44ca1914313dccd98d94c1ddbd`. [Журнал](build-peer.log) |
| `cargo build --locked -p hydracache-server --bin hydracache-server` | 0 | `target/debug/hydracache-server.exe` · `38b71a0434b147570b89122d67056f2048e2ba7c6d85a5d766deb9a47cb7759a`. [Журнал](build-daemon.log) |

## Независимая проверка tester

1. Из корня дерева сверить `docs/testing/imap/0.75/od7-local-plan021/A/files.sha256`. Манифест содержит исходники этапа и материалы в каталоге `A`, кроме самого манифеста.
2. Повторить команды зелёных прогонов. Для проверки чувствительности временно применить изменения из секций `mutation before` и `mutation after` в отдельной копии и сверить конкретное упавшее утверждение с журналом. Для P1 исходное воспроизведение — тот же регрессионный тест с преждевременным `Unsupported/Never` в обеих локальных ветках.
3. В среде с loopback TCP повторить серверный HC/2 без `--skip`, межпроцессные интеграционные тесты Rust SDK и полный Java SDK. Для Java выставить `HC2_JAVA_INTEROP_SERVER` и `HC2_JAVA_DAEMON` в пути к двум собранным бинарникам в `target/debug`. Проводную проверку CAS с положительным TTL выполнить через protobuf, поскольку SDK отклоняет его до отправки.

## Пропуски и остаточные риски

В песочнице пропущены серверный тест с реальным сокетом, межпроцессные и сетевые тесты Rust SDK и Java TCP/mTLS interop. Два плановых миллионных прогона transport остались проигнорированными. Распределённый допуск CAS и Batch покрыт условиями с обоими значениями флага источника времени. Живой chrony и Linux Clippy не запускались в этой доработке.
