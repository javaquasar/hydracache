# PLAN-027.2 · Отчёт developer

База `c7f343a54679a085d7b0f9232f47cf5a622520ad`, принятый этап 027.1.
Windows 10.0.26200.0, Rust и Cargo 1.94.0. 

## Красный прогон

Сохранён патч с тестами на исходном продукте. `rustfmt +1.94.0 --edition 2021
--config skip_children=true` на пяти файлах, `git diff --check HEAD -- crates`
и обе проверки патча, `git --no-optional-locks apply --cached --check` на
индексе и `git apply --reverse --check` на рабочем дереве, завершились с кодом 0. [Патч](../red/expected-behavior.patch),
[SHA-256 входов](../red/inputs.sha256)

| Файл | Проверяемые расписания |
|---|---|
| `crates/hydracache-cluster-raft/src/put_continuity.rs` | Обратный переход состава, старый кандидат и proof, автоматически созданный пустой выход, оба порядка ConfChange и сертификата в одном применении, ошибка сохранения состава. |
| `crates/hydracache-cluster-raft/tests/plan020_put.rs` | Явный выход из joint, ACK только одного большинства, удаление прежнего лидера на стороне лидера и follower, лидер только в outgoing, удалённый владелец. |
| `crates/hydracache-cluster-raft/tests/read_index_075.rs` | Запрос follower в составе из четырёх голосующих. Лидер получает ACK от третьего узла. После удаления четвёртого владелец остаётся на старом составе, тест проверяет отсутствие ответа на пересчитанном кворуме. Отдельное расписание задерживает сам запрос до следующего состава и проверяет индекс ответа лидера. |
| `crates/hydracache-server/src/imap_put_continuation_tests.rs` | Точный принятый сертификат, оба порядка NodeLeft и удаления голосующего, смена состава без смены эпохи, владелец-leader и владелец-follower. |
| `crates/hydracache-server/src/imap_put_confirmation_revalidate_tests.rs` | Смена состава во время probe и после доставки proof, задержанный ответ старого контекста, ожидание явного выхода из joint до исходного срока. |

Tester может воспроизвести красный прогон на указанной базе с применённым
патчем. В текущем рабочем дереве патч уже представлен этими пятью файлами.
Команды красного прогона:

```powershell
$env:CARGO_INCREMENTAL = '0'
$env:CARGO_PROFILE_TEST_DEBUG = '0'
$env:CARGO_PROFILE_DEV_DEBUG = '0'
$env:CARGO_BUILD_JOBS = '4'
cargo +1.94.0 test --locked -p hydracache-cluster-raft --lib -- plan027_ --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --test plan020_put --test read_index_075 -- plan027_ --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --features test-failpoints --lib -- plan027_configuration_save_failure_revokes_all_watches --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan027_ --nocapture --test-threads=1
```

Красный прогон, полные проверки и порчи описаны в [итогах этапа](../README.md).

## Проверки Linux

Выполнять из корня Linux-копии, последовательно. Профиль без feature и профиль
с трассировкой нужны для G5. Серии Python относятся к 027.7.

```bash
export CARGO_INCREMENTAL=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_BUILD_JOBS=4
cargo +1.94.0 test --locked -p hydracache-server --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- plan027_ --nocapture --test-threads=1
cargo +1.94.0 clippy --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- -D warnings
cargo +1.94.0 clippy --locked -p hydracache-cluster-raft -p hydracache-server --all-targets -- -D warnings
cargo +1.94.0 clippy --locked -p hydracache-cluster-raft -p hydracache-server --all-targets --all-features -- -D warnings
cargo +1.94.0 test --locked -p hydracache-cluster-raft -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --features od7-read-trace -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test imap_read_barrier_075 --test imap_partition_topology_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-client-hc2 --test reconnect_repair -- --test-threads=1
cargo +1.94.0 xtask doc-check
```

Для диагностического вывода после 027.2 использовать отдельную измерительную
Linux-копию. `M3_ROOT` должен указывать на существующий абсолютный родительский
каталог. Дочерние каталоги создаёт стенд.

```bash
observer=docs/testing/imap/0.75/od7-local-plan004/observer.patch
git apply --check "$observer"
git apply "$observer"
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process --no-run

export HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_M3_HOLD=0 HYDRACACHE_M3_HISTORY=0
export HYDRACACHE_M3_EXTRA_KEYS=0 HYDRACACHE_M3_SECOND_COPY=0
export HYDRACACHE_M3_CLEAR_ON_RELEASE=0 HYDRACACHE_M3_EXPECT_SECOND_TIMEOUT=0
unset HYDRACACHE_M3_IMAGE_SHA256 HYDRACACHE_M3_IMAGE_BYTES

run_m3() {
  HYDRACACHE_M3_WRITERS="$1" HYDRACACHE_M3_EPOCH="$2" HYDRACACHE_M3_DIR="$M3_ROOT/$2" \
    cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- \
      imap_m3::imap_m3_drain_diagnostic --exact --ignored --nocapture --test-threads=1
}
run_m3 0 plan0272-w0-001
```

После успешного контроля зафиксировать `M3_IMAGE_SHA256` и `M3_IMAGE_BYTES`
из `clean_fixture.data.copy.image_sha256` и `encoded_image_bytes`
в `$M3_ROOT/plan0272-w0-001/timeline.jsonl`. Сохранить коды выхода и каталоги
обоих прогонов.

```bash
export HYDRACACHE_M3_IMAGE_SHA256="$M3_IMAGE_SHA256" HYDRACACHE_M3_IMAGE_BYTES="$M3_IMAGE_BYTES"
run_m3 1 plan0272-diag-one-001
run_m3 2 plan0272-diag-two-001

for run in plan0272-diag-one-001 plan0272-diag-two-001; do
  HYDRACACHE_M3_DIR="$M3_ROOT/$run" \
    cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- \
      imap_m3::epoch_store::plan014_epoch_store --exact --ignored --nocapture --test-threads=1
done
```
