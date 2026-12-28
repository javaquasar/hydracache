# PLAN-021 A · отчёт исполнителя

Исходная ветка `docs/0.75-od7-latency-budget`, HEAD `55ad26febd279b4febac7f8f405460eaa4419399`. В разрешённых исходниках, SDK и COMPAT до работы не было изменений. Во время проверок HEAD перешёл на `cb020bf515e441f4bfe4ea760055542bef9e2841` с документами PLAN-022. Сравнение двух HEAD подтвердило одинаковые файлы этапа A и одинаковый PLAN-021. [Diff этапа](stage-a.patch), [проверка diff](diff-check.log), [манифест файлов](../files.sha256).

## Изменения

| Путь от корня | Функции и проверка |
|---|---|
| `crates/hydracache-server/src/hc2.rs` | `dispatch_invocation_async` отклоняет ненулевой CAS после проверки метаданных и просматривает локальный Batch до первого элемента. `to_client_request` сохраняет защиту от случайной нормализации, `admitted_distributed_operation` сохраняет прежний отказ независимо от флага времени. Тесты сверяют protobuf, прежнее значение, `GetTtl`, счётчик мутаций и события backend при обоих режимах изоляции. |
| `crates/hydracache-server/src/hc2_bulk.rs` | Регрессия для `normalize` проверяет отказ смешанного Batch и допуск нулевого CAS с обоими значениями флага источника времени. |
| `crates/hydracache-client-plane-spike/src/bin/hc2_java_interop_server.rs` | `apply_invocation` проверяет одиночный CAS и все элементы пакета до захвата Store. `InteropService::handle_invocation` отправляет отказ без события. Тест вызывает общий обработчик до транспортного слоя и считывает кадры из его выходной очереди. |
| `crates/hydracache-client-hc2/src/client.rs`, `crates/hydracache-client-hc2/src/types.rs`, `crates/hydracache-client-hc2/tests/reconnect_repair.rs` | `compare_and_set` и `batch_outcomes` вызывают `validate_legacy_cas_ttl` до конвертации. Проверены обычный и recovering-клиент, одиночный и пакетный API, некорректный диапазон, ноль, обычный PUT и отсутствие отправок. |
| `sdks/java/hydracache-client-hc2/src/main/java/io/hydracache/client/hc2/internal/GrpcHydraCacheClient.java` | `compareAndSet` и `batchOutcomes` завершают вызов локальной ошибкой `UNSUPPORTED/NEVER`, сохраняя проверку границ. Фабрика канала с пакетной видимостью позволяет использовать ту же реализацию рукопожатия и регистрации вызовов в тесте без TCP. |
| `sdks/java/hydracache-client-hc2/src/test/java/io/hydracache/client/hc2/LegacyCasTest.java`, `sdks/java/hydracache-client-hc2/src/test/java/io/hydracache/client/hc2/internal/LegacyCasChannel.java` | Проверены обычный и recovering-клиент, CAS, Batch и Batch outcomes, отсутствие отправок, границы длительности, ноль и обычный PUT. Граница теста проходит через gRPC `ClientCall`. |
| `sdks/java/hydracache-hazelcast-facade/src/main/java/io/hydracache/hazelcast/HydraMap.java`, `docs/COMPAT.md` | JavaDoc четырёхаргументного `replace` описывает отказ, COMPAT фиксирует датированную границу старого округления и поведения на проводе. |

## Результаты по критериям

| Критерий | Наблюдение |
|---|---|
| K1 | До исправления одиночный CAS при совпадении записывал `B` без срока при обоих режимах изоляции, с двумя мутациями и двумя событиями вместе с контрольным PUT. Смешанный Batch также записывал `other=X` и доводил оба счётчика до трёх. На исходных SDK каждая из длительностей 1 нс, 1 мс и 1 мс + 1 нс отправлялась по проводу тестового транспорта. [Исходный прогон](before.log). |
| K2 | После исправления локальный raw protobuf получил `Unsupported/Never`. Сохранились `A`, остаток TTL 975 мс и одна мутация с одним событием от контрольного PUT. К исходному дедлайну ключ истёк. В смешанном Batch отсутствует `other`. Проверки распределённого допуска и нормализации дали одинаковый результат для обоих значений флага времени. Peer сохранил `A` и отправил только событие контрольного PUT. Для всех проверенных положительных сроков Rust и Java SDK выполнили ноль отправок в обоих режимах. [Повтор](after.log). |
| K3 | Нулевой CAS при совпадении создаёт запись без срока, при несовпадении сохраняет значение и TTL. Обычный PUT сохраняет срок. Для успешного PUT, нулевого CAS и успешного Batch сохранены старые байты. Старые байты округлённого 1 нс равны явному нулю. [Байты](legacy-wire.md). |
| K44 | Три требуемых отрицательных контроля и дополнительный контроль событий interop peer упали на ожидаемых утверждениях. Исходники восстановлены с совпадающими SHA-256. [Чувствительность](sensitivity.md). |
| K45 | Исходное состояние, отдельный diff, команды, результаты и SHA-256 сохранены. Независимые tester и reviewer ещё не выполняли проверку. |

## Команды и фактические результаты

Каждая сборка выполнялась после завершения предыдущей. Установлены `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4`. В таблице `cargo` означает `cargo +1.94.0`.

Для Maven использована офлайн-команда `mvn -o -B -ntp -Dmaven.repo.local=target/plan021-maven-cache -f sdks/java/pom.xml -pl hydracache-client-hc2 -am`. Локальный кеш был скопирован в игнорируемый Git каталог `target/plan021-maven-cache`. При итоговом прогоне Surefire получил `-DargLine=-Djava.io.tmpdir=<абсолютный путь target/plan021-java-tmp>`, поскольку песочница закрывает штатный временный каталог для очистки JUnit.

| Команда | Код выхода | Фактический результат |
|---|---:|---|
| Исходный сервер, `cargo test --locked -p hydracache-server --lib -- plan021_ --nocapture --test-threads=1` | 101 | 4 прошли, 3 упали. [Журнал](before-server-complete.log). |
| Исходный Rust SDK, `cargo test --locked -p hydracache-client-hc2 --lib --tests -- plan021_legacy_ --nocapture` | 101 | 1 упал, 6 нежелательных отправок в каждом режиме. [Журнал](before-rust-sdk.log). |
| Исходный interop peer, `cargo test --locked -p hydracache-client-plane-spike --bin hc2_java_interop_server -- plan021_ --nocapture --test-threads=1` | 101 | 1 упал на Store. Три события, включая два лишних. [Журнал](before-peer-handler.log). |
| Исходный Java SDK, Maven с `-Dtest=LegacyCasTest -Dsurefire.failIfNoSpecifiedTests=false test` | 1 | 1 упал на числе отправок. По 14 вызовов вместо 5 в каждом режиме, включая 9 вызовов с положительным сроком. [Журнал](before-java-sdk-workspace.log). |
| Сервер после правки и после восстановления, `cargo test --locked -p hydracache-server --lib -- plan021_ --nocapture --test-threads=1` | 0 в обоих | 7 прошли в каждом прогоне. [Первый](after-server.log), [после контролей](server-restored.log). |
| Peer после правки и после восстановления, `cargo test --locked -p hydracache-client-plane-spike --bin hc2_java_interop_server -- plan021_ --nocapture --test-threads=1` | 0 в обоих | 1 прошёл в каждом прогоне. [Первый](after-peer.log), [после контролей](peer-restored.log). |
| Rust SDK после правки, `cargo test --locked -p hydracache-client-hc2 --lib --tests -- plan021_legacy_ --nocapture` | 0 | 1 прошёл. [Журнал](after-rust-sdk.log). |
| Расширенный Rust SDK, `cargo test --locked -p hydracache-client-hc2 --lib --test reconnect_repair` | 0 | 10 библиотечных и 6 интеграционных тестов прошли. [Журнал](rust-sdk-local-suite.log). |
| Серверный HC/2, `cargo test --locked -p hydracache-server --lib -- hc2::tests:: hc2::bulk:: --test-threads=1` | 101 | 21 прошёл, 1 упал с Windows 10013 при подключении к loopback. [Журнал](server-hc2.log). |
| Тот же HC/2 с `--skip real_socket_requires_mtls_dispatches_pushes_and_drains_to_zero` | 0 | 21 прошёл. [Журнал](server-hc2-in-memory.log). |
| Java SDK, Maven с `-Dtest=!GrpcHydraCacheClientInteropTest test` | 0 | 16 прошли. [Журнал](java-sdk-local-suite.log). |
| `cargo build --locked -p hydracache-client-plane-spike --bin hc2_java_interop_server`, затем `cargo build --locked -p hydracache-server --bin hydracache-server` | 0 в обоих | Собраны два бинарника для полного Java-прогона. [Peer](build-peer.log), [демон](build-daemon.log). |
| Полный Java SDK, Maven с `test` и двумя локальными бинарниками в `HC2_JAVA_INTEROP_SERVER` и `HC2_JAVA_DAEMON` | 1 | Из 30 тестов 17 прошли. Все 8 падений и 5 ошибок в классе TCP/mTLS interop. В пяти сценариях соединение недоступно до TLS, в остальных отказ до TLS привёл к `RECONNECT_IDEMPOTENT` вместо ожидаемой ошибки сертификата с `NEVER`. [Журнал](java-sdk-full.log). |
| `mvn -o -B -ntp -Dmaven.repo.local=target/plan021-maven-cache -f sdks/java/pom.xml -pl hydracache-hazelcast-facade -am -DskipTests compile` | 0 | Java SDK и фасад скомпилированы. [Журнал](java-facade-compile.log). |
| `cargo check --locked -p hydracache-server -p hydracache-client-plane-spike --all-targets` | 0 | Проверка сборки. [Журнал](check-all-targets.log). |
| `cargo fmt --all -- --check` | 1 | Ограничение длины командной строки Windows, OS 206. [Журнал](fmt.log). |
| `cargo fmt -p hydracache-server -p hydracache-client-plane-spike -p hydracache-client-hc2 -- --check` | 0 | Форматирование трёх затронутых Rust-пакетов. [Журнал](fmt-scoped.log). |
| `git diff --check` по файлам этапа и `git apply --check --reverse --whitespace=nowarn` по сохранённому diff | 0 в обоих | Проверка diff и соответствия рабочим файлам. [Журнал](diff-check.log). |

Прочие попытки настройки среды. Первый серверный прогон с ошибочно записанным тегом старого успешного ответа был повторён на той же реализации после сверки тега с protobuf и исходными байтами. Первый вариант peer-теста упёрся в Windows 10013 при попытке подключения. Попытки Maven с кешем по умолчанию, с явным пользовательским кешем и с неполной рабочей копией завершились кодом 1 до тестов. Исходный Java-тест повторён с полной рабочей копией кеша. Первый Java-прогон исправления прошёл утверждения и завершился кодом 1 на очистке `@TempDir`. Повтор с рабочим временным каталогом подтвердил результат. [TCP](before-peer.log), [первый Maven](before-java-sdk.log), [явный кеш](before-java-sdk-explicit-cache.log), [неполный кеш](before-java-sdk-local.log), [копирование кеша](java-cache-expanded.log), [очистка TempDir](after-java-sdk.log).

## Воспроизведение tester

1. Сверить 11 записей из `A/files.sha256` из корня рабочего дерева с теми же байтами файлов. При другой нормализации окончаний строк сверить patch с Git. До тестов сравнить ограниченный diff с `stage-a.patch`.
2. Повторить команды для `plan021_` и `plan021_legacy_`, Java `LegacyCasTest` и отрицательные контроли по их журналам. Для исходного прогона применить только тесты и два тестовых шва транспорта к отдельному рабочему дереву на исходном HEAD.
3. В среде с loopback TCP отдельно повторить широкий HC/2 и полный Java SDK с `HC2_JAVA_INTEROP_SERVER` и `HC2_JAVA_DAEMON`, указав отдельно собранные бинарники. Для проверки проводного отказа использовать protobuf напрямую, обходя обновлённый SDK. Сопоставить результаты с задержанным чтением TTL и подпиской на события.
4. Clippy с `--all-features` остаётся за Claude на Linux. Проверка распределённых веток в A выполнялась на уровне допуска и `normalize` с обоими флагами времени. Живой chrony не запускался. Межпроцессные тесты Rust SDK из `grpc_process.rs` не запускались без фильтра из-за того же ограничения TCP.
