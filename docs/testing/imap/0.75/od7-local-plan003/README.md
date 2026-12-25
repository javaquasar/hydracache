# PLAN-003 · локальная проверка 25.12.2026

[План](../../../../plans/0.75/PLAN-003.md) · [Результаты V4.7f](../od7-read-refusal-analysis.md#plan003-evidence) · [Статус](../od7-pipeline-status.md#plan003-status)

Набор `od7-plan003-075-20261225-2242`. В `baseline` сохранены исходники обоих проектов на начало этапа, в `final` — снимок версии, история изменений этапа и первичные данные. Сначала проверить SHA-256 по манифестам. В распакованном каталоге результатов выполнить `python -B replay.py` на рабочей копии. Скрипт проверяет состав, корни и парность и записывает заново пять таблиц. Сопоставлять по ключам столбцов, единицы времени указаны в заголовках.

- [flush.csv](flush.csv) — 20 пар в отдельных процессах, порядок политик чередуется. В каждом вызове 4 000 пакетных записей и полная сверка после открытия. Время заканчивается до повторного открытия. Дедлайн 25 с на весь процесс строже для этой короткой работы, чем таймер отсутствия движения. Профиль отличается от длительной нагрузки по времени и объёму.
- [install.csv](install.csv) — по восемь повторов после нулевого прогрева. Сравнение движков `m13-base` и `m13-fork` на старом сервере отделено от `k3-01` на штатном. В последнем случае одинаковые фазы сгруппированы тремя способами. `one_operation_guarded` задаёт лимит пакета в одну операцию без смены новой реализации. Интервал от входа в callback до возврата включает выход из него. Выбран самый длинный интервал каждой установки. Время до входа включает создание снимка Raft. `populated` означает одну материализованную старую строку с TTL и одну отложенную, а не второй полный образ.
- [view.csv](view.csv) — 12 активных партиций, два размера значения и два порядка плеч. Внутри профиля сопоставляются одинаковые ключи, ID, номер операции и партиция. `warm` использует одну партицию. Для `mixed` рабочий набор шире восьми представлений. При 4 096 ID запись получает отказ по вместимости, `flushed=0`. Эти времена нельзя трактовать как стоимость принятой записи. `readiness_metadata` обходит 271 номер с чтением 12 заполненных префиксов.
- [baseline-k10.csv](baseline-k10.csv) и [k10-01.csv](k10-01.csv) — один и тот же тест на двух версиях. Последнее открытие для аудита учтено у каждого seed. С 13-й попытки сбоев больше нет. Число фактически затронутых сбросов различается. Это проверка конечности и сохранности данных.

## Как повторить

Использовались Ubuntu в WSL, Rust 1.94.0, четыре задания сборки, отладочные символы профилей dev и test выключены и `CARGO_INCREMENTAL=0`. Для серверных тестов и проверок контрактов использовать дерево соответствующего коммита, включая историю Git для H18. В диагностике указывать ещё не существующие файлы. Сборку и каждый профиль запускать отдельно, сохранять stdout, stderr и код возврата. Отделять стоимость контакта с диском от нагрузки соседних процессов.

```text
cargo test --locked -p hydracache-server -p hydracache-cluster-raft --lib -- --test-threads=2
cargo test --locked -p hydracache-observability --lib
cargo test --locked -p hydracache-server --features od7-read-trace --lib imap_k2_
cargo clippy --locked -p hydracache-server --lib --tests --features od7-read-trace -- -D warnings
HYDRACACHE_INSTALL_COST_JSONL=k3-01.jsonl cargo test --release --locked -p hydracache-server --lib m12_install_cost_local -- --ignored --test-threads=1
HYDRACACHE_IMAP_K2_JSONL=k2-01.jsonl cargo test --release --locked -p hydracache-server --lib imap_k2_metadata_view_local -- --ignored --test-threads=1
cargo test --release --locked -p hydracache-server --lib m12_install_observation_cost_local -- --ignored --nocapture
cargo test --release --locked -p hydracache-server --lib replacement_converges_after_lost_messages_disk_errors_and_restarts -- --nocapture
cargo test --locked -p xtask --test imap_contract_075
cargo test --locked -p hydracache-client-plane-spike --test generation_compatibility
cargo test --locked -p hydracache-client-hc2 --test reconnect_repair
cargo xtask imap-contract-check --release 0.75
cargo xtask client-plane-compat-check --require-complete
mvn -o -f sdks/java/hydracache-client-hc2/pom.xml -Dtest=WireCompatibilityTest,RecoveringHydraCacheClientTest test
python -B -m unittest discover -s sdks/python/hydracache-client-hc2/tests -v
```

Для Python добавить SDK и зависимости из его lock в путь импорта. Для H18 требуются Maven и JDK 17. Для отдельного форка выполнить `cargo test --lib`, `cargo test --release --features testing --lib`, `cargo test --release --features testing --test test_crash_recovery`. Бинарник `cargo test --release --test pool_progress --no-run` запускать с `flush_each_write` или `flush_every_200`, затем `--exact --ignored --nocapture`. Для проверки K1 на базовом сервере в одноразовой копии использовать `[patch.crates-io.hydra-sled]` с локальным `path`. Проверить, что исчезли только источник и сумма пакета. В обычном дереве зависимость не менять.
