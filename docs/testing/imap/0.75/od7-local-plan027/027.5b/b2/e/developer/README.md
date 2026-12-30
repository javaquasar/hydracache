# 027.5b2e — ход часов Raft

## A. Диагностика

Сборка с `od7-read-trace` включает диагностику при `HYDRACACHE_M3_RAFT_TIMING=1`. Каждый процесс пишет в stderr строки с префиксом `HYDRACACHE_M3_RAFT_TIMING`, числовым Raft ID, порядковым номером `seq` и монотонным временем `mono_ns`. Raft-события получают номера под mutex. При обработке журналов порядок внутри процесса восстанавливается по `seq`, поскольку потоки записывают строки после выхода из mutex.

| Событие | Данные |
| --- | --- |
| `tick` | Фактический интервал от предыдущего вызова `raw_node.tick()`, ожидание Raft mutex, `election_elapsed` до и после, randomized timeout перед тиком, новые просроченные периоды. Строка появляется при интервале строго меньше 25 мс или строго больше 100 мс. |
| `summary` | Накопленные числа тиков, коротких и задержанных интервалов, просроченных периодов, максимальная длина последовательности коротких интервалов и максимальное ожидание mutex. Запись идёт на первом тике по истечении очередных 5 с и при остановке grid drive. Просроченный срок считается один раз, даже если его снова покрывает опоздание следующего Burst-тика. |
| `drive` | Для `drive_grid_once` дольше 100 мс записываются общая длительность, суммарное время ожидания отправок и результат цикла. Ожидание учитывается по группам параллельных отправок, включая вызовы из синхронизации состава и вывода узла. |
| `transition` | Роль, термин и лидер до и после операции, источник `tick`, `inbound`, `campaign` или `transfer`. Для входящего сообщения указываются тип, Raft ID отправителя и термин сообщения. При изменении этих полей пишется одна строка на операцию независимо от числа PUT. |

Под mutex снимаются числовые поля и состояние Raft. Форматирование и запись новых строк выполняются после освобождения mutex. Записи содержат только метаданные событий. Существующий разбор M3 проверен на журнале с новым префиксом и строкой результата PUT.

## B. Интервал

Производственный `spawn_grid_drive` создаёт интервал с `MissedTickBehavior::Delay`. При `HYDRACACHE_M3_RAFT_TICK_BURST=1` сборка с `od7-read-trace` выбирает Burst. Первый тик остаётся немедленным.

## Файлы

- `crates/hydracache-cluster-raft/src/od7_raft_timing.rs` — часы процесса, счётчики просрочки и формат новых строк.
- `crates/hydracache-cluster-raft/src/lib.rs` — точки съёма данных у тика, обработки входящего сообщения, кампании и передачи лидерства.
- `crates/hydracache-server/src/grid_host.rs` — интервал grid drive, замер цикла и ожидания отправок, итоговые счётчики при выходе.
- `crates/hydracache-server/src/grid_raft_clock_tests.rs` — E1–E6 на остановленных часах Tokio, с производственным `grid_drive_interval` и управляемой доставкой на реальных Raft runtimes.
- `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` — проверка разбора журнала с перемежающимися timing-строками и строкой ответа PUT.

## Детерминированные проверки

| Тест | Проверяемый результат |
| --- | --- |
| E1 | После паузы 500 мс и свежего heartbeat выполняется один немедленный тик, известный лидер сохраняется. На исходном Burst и на диагностике A без правки наблюдалось `(10, None)` вместо `(1, Some(1))`. |
| E2 | После освобождения на 499-й мс до следующего тика проходят 50 мс. |
| E3 | Отдельный поток удерживает настоящий Raft mutex. При освобождении за 1 мс до следующего срока два фактических тика могут сблизиться до 1 мс. |
| E4 | После паузы и недоступности прежнего лидера оставшийся кворум выбирает нового лидера в следующем термине. |
| E5 | Шесть раз heartbeat прежнего лидера возвращает follower из предварительных выборов в том же термине. Пока лидер неизвестен, старый ReadIndex отклоняется при подготовке. После восстановления отозванная регистрация блокирует отправку предложения PUT. Свежая регистрация с новым ReadIndex допускает предложение и применение. |
| E6 | Положительный pre-vote от второго избирателя приходит до старого heartbeat и переводит кандидата в следующий термин. Heartbeat прежнего термина не возвращает известного лидера. |

## Команды проверок

Сборки выполнялись по одной в существующем `target`. Окружение Cargo:

```powershell
$env:CARGO_INCREMENTAL = '0'
$env:CARGO_PROFILE_TEST_DEBUG = '0'
$env:CARGO_PROFILE_DEV_DEBUG = '0'
$env:CARGO_BUILD_JOBS = '4'
```

```powershell
cargo +1.94.0 test --locked -p hydracache-server --lib raft_clock_tests::e1_ -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib raft_clock_tests::e1_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib raft_clock_tests:: -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib raft_clock_tests:: -- --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- grid_host:: plan0 --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- grid_host:: plan0 --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --lib --tests -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --features od7-read-trace --lib --tests -- --test-threads=1
cargo +1.94.0 clippy --locked -p hydracache-server --all-targets -- -D warnings
cargo +1.94.0 clippy --locked -p hydracache-server --features od7-read-trace --all-targets -- -D warnings
cargo +1.94.0 clippy --locked -p hydracache-cluster-raft --all-targets -- -D warnings
cargo +1.94.0 clippy --locked -p hydracache-cluster-raft --features od7-read-trace --all-targets -- -D warnings
cargo +1.94.0 fmt -p hydracache-server -p hydracache-cluster-raft
cargo +1.94.0 fmt --all -- --check
cargo +1.94.0 fmt -p hydracache-cluster-raft -p hydracache-server -- --check
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process imap_m3::clean::read_index_trace::tests -- --test-threads=1
git diff --check -- crates
```

Для второго запуска E1 в части A и после восстановления E1–E6 с трассой устанавливалась `HYDRACACHE_M3_RAFT_TIMING=1`. При проверке переключателя обе команды E1 выполнялись без `--nocapture` с `HYDRACACHE_M3_RAFT_TICK_BURST=1`. Разбиение `cargo +1.94.0 fmt -p <пакет> … -- --check` использовало порядок `workspace.members` и шесть аргументов `-p` на вызов.

## Результаты

| Набор | Обычная сборка | С `od7-read-trace` |
| --- | --- | --- |
| E1–E6 | 6 из 6 | 6 из 6 |
| `grid_host::` | 69 прошли, 1 таймаут TLS | 69 прошли, 1 таймаут TLS |
| `plan0` | 257 из 257 | 364 из 364 |
| Raft, `--lib --tests` | 270 прошли, 4 игнорируемых | 313 прошли, 4 игнорируемых |
| Clippy, оба пакета, `--all-targets -- -D warnings` | Прошёл | Прошёл |
| E1 с переключателем Burst | Прошёл | Ожидаемый отказ `(10, None)` |

После восстановления файлов E1–E6 снова прошли по 6 из 6 в обеих сборках. В сборке с включённым сбором диагностики тестовый прогон вывел строки тиков, перехода в `PreCandidate` по тику и переходов по входящим сообщениям. `git diff --check` прошёл.

Разбор M3 прошёл 73 теста, включая `plan027_m3_ignores_raft_timing_lines_in_member_logs`. Для этого прогона использован временный Windows-адаптер разбора в `crates/hydracache-server/tests/support/imap_m3.rs` и `crates/hydracache-server/tests/support/imap_m3_clean.rs`. Оба файла восстановлены побайтно. Живой сценарий и процессы участников при этой проверке не запускались.

## Порчи

| Порча | Селектор после `--lib` | Результат |
| --- | --- | --- |
| 1. Вернуть Burst | `raft_clock_tests::e1_` | E1 завершился с кодом 101. Получено `(10, None)` вместо `(1, Some(1))`. |
| 2. Заменить Delay на Skip | `raft_clock_tests::e2_` | E2 завершился с кодом 101. Измерено 1 мс вместо 50 мс. |
| 3. Прекратить тики после просрочки | `raft_clock_tests::e4_` | E4 завершился с кодом 101 по таймауту следующего тика `the grid drive stopped ticking`. |

Каждая порча запускалась отдельно командой `cargo +1.94.0 test --locked -p hydracache-server --lib <селектор> -- --test-threads=1`. Для третьей порчи интервал возвращался через временную обёртку, которая переставала выдавать тики после просрочки не менее одного периода. В тесте на время прогона использовался тип этой обёртки. Утверждения и сроки тестов совпадают во всех прогонах.

Файлы восстановлены после каждой порчи и повторно сверены по SHA-256:

```text
87965fe25247404af6358718fb3d176cc2b7e27641dab58a5207a5c0b72bf69e  crates/hydracache-server/src/grid_host.rs
f8a29e6a0afe1f4a21ac2d22f55d50c23275a256eaa86c87c44fad1c21cb779b  crates/hydracache-server/src/grid_raft_clock_tests.rs
```

## Ограничения проверок

- В обеих сборках серверный TLS-тест `grid_host::tests::sink_verifies_peer_against_configured_ca` завершился по трёхсекундному таймауту. Отдельная локальная проверка через `python -` создала слушающий TCP-сокет на `127.0.0.1:0`. Вызов `client.connect(listener.getsockname())` получил `WinError 10013`.
- `cargo fmt --all -- --check` достиг ограничения Windows на длину вызова rustfmt с кодом 206. Проверка обоих изменённых пакетов и отдельных групп по шесть пакетов из `workspace.members` прошла. Так проверены все 36 пакетов рабочего пространства.
- E3 воспроизводит сжатие после ожидания mutex на остановленных часах. Частота такого сжатия и предварительных выборов в двух живых сериях остаётся предметом замера на Linux.
- В E5 после восстановления того же термина подготовительный callback может выполниться для ранее полученного ReadIndex. Проверка допуска к прямому предложению отклоняет отозванную регистрацию. E5 отдельно проверяет отсутствие отправки и применения такого предложения.

## Независимое воспроизведение

Проверка E1–E6 использует обе сборки из списка команд. Для быстрого прогона достаточно заменить фильтры `grid_host:: plan0` на `raft_clock_tests::`. Повторить E1 с `HYDRACACHE_M3_RAFT_TICK_BURST=1`. При наличии фичи ожидается красный E1 с потерей известного лидера, в обычной сборке он проходит.

Для живых серий используется одна сборка с `od7-read-trace`. Значение `HYDRACACHE_M3_RAFT_TIMING=1` включает сбор строк. Для первой серии установить `HYDRACACHE_M3_RAFT_TICK_BURST=1`, для второй убрать переменную. Для контрольной серии убрать `HYDRACACHE_M3_RAFT_TIMING` и сохранить выбранный режим часов. Использовать одинаковую нагрузку и параметры M3, отдельные каталоги доказательств. Сопоставлять `summary.compressed` и переходы в `PreCandidate` по всем трём журналам. Поля `drive.send_wait_ns`, `tick.lock_wait_ns` и `tick.election_elapsed_before` позволяют связать задержку и выборы внутри процесса.

