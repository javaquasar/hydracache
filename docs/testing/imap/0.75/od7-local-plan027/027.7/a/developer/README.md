# 027.7a · Журнал значений и такты Raft

- `crates/hydracache-server/src/imap_value_journal.rs`, `grid_host.rs` и `imap_value_flush_tests.rs` — тестовый барьер внутри `sync_disk` перед вызовом sled. PUT и `drive_grid_once` выполняются отдельными задачами одного runtime с одним worker.
- `crates/hydracache-server/src/imap_value_repair_owner.rs` и `imap_value_snapshot.rs` — Delta и Seal проверяют допуск и записывают batch под Raft. Сброс выполняется после освобождения Raft под блокировками приёмника и партиции. Перед ACK заново проверяются размещение и сертификат. Повторная Delta проходит тот же барьер.
- `crates/hydracache-server/src/imap_value_{journal,delta,snapshot}.rs` и `crates/hydracache-cluster-raft/src/od7_raft_timing.rs` — при feature `od7-read-trace` и `HYDRACACHE_M3_RAFT_TIMING=1` операции дольше 100 мс дают строку `event=value_store` с `op`, `duration_ns` и служебными полями тайминга. Все строки Raft Timing проходят через `od7_epoch_trace::write_row`.

## Красный и зелёный прогоны

Красный прогон — с временным обходом `block_in_place` PUT дошёл до барьера. Ожидание `tick_completed` завершилось тайм-аутом, код выхода 101.

Зелёный прогон — пять тестов проверили порядок `flush_enter → tick_completed → flush_release → response`. При смене эпохи 3 → 4 на другой партиции получатель отказал в ACK старой Delta. Повтор с манифестом новой эпохи завершился Seal. После повторного открытия образ совпал с исходным по сертификату версии 1.

После ревью тесты и условие `block_in_place` изменены. Итог и последние прогоны — в [решении](../claude.md).
