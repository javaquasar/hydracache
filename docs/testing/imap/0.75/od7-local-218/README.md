# §218. Контроллер P1 и остановка на границе SDK

[Результаты](../od7-read-refusal-analysis.md#od7-218) · [Машинная сводка](verification.json) · [Следующий этап](../od7-h3-fixture-and-h2-process-plan.md#od7-218-next)

Проверки выполнены офлайн. Нативные окна использовали виртуальные часы и обработчик в памяти. Выполнено 0 реальных GET, 0 реальных обменов R9 и 0 из 48 окон P1 на действующей группе.

## Что проверено

- [Нативный тест](../../../../../crates/hydracache-server/tests/support/od7_phase217.rs) сохраняет допуск, отметку SDK, вход в обработчик и результат по каждому ID. Управляемый барьер проверен до допуска, после отметки SDK и после фактического входа в обработчик. При исчерпании дренажа сохраняется незавершённый ID. Отметка SDK устанавливает порядок допуска и не подтверждает отправку в сеть.
- [Контроллер](../../../../../scripts/imap/od7-h4-prime/local218/controller218.py) проверил сохранённый пустой контроль §215 отдельно. Регистрация этого контроля не покрыла 1 568 с для 48 окон и одной свободной серии R9, две лестницы и дополнительные затраты.
- На управляемых копиях контроллер связал S2, поколения E 75001, 75002 и 75003, исходную карту R11, два плана CellPlan с seed 75007, две квитанции заполнения по 271 подтверждению и закреплённый вектор версий. Снимки по обе стороны этапа сверялись с той же картой и версиями. Граница 750 мс в пересчёте относится к времени снимка относительно этапа. Период работы реального контроля готовности в этом прогоне не измерялся.
- После двух управляемых лестниц принята одна свободная серия R9 из 6 предварительных, 12 прогревочных и 10 002 зачётных обменов. Все три участника предоставили квитанции завершения. Управляемая медиана равна 200 мкс при минимуме 180 мкс.
- Зарегистрированы четыре соседние пары на каждую из шести ячеек с обратным порядком ячеек между парами и пределом ±5%. По первому ключу принята одна виртуальная пара C1 128 Б с 32 000 завершёнными ID. Нативный R8 4 КиБ проверен дополнительно на 16 000 ID по той же подготовке вне порядка пары. Маршрут и поколение сверены по плану через границы циклов обоих размеров. Остальные 46 окон не наблюдались. Закрытие осталось в отказе Q4 из-за отсутствия свидетельства безопасного ухода с данными, в том числе при нулевых кодах выхода.

## Воспроизведение

Комплект расположен в `target/od7-pipeline-075/section-218`. `issuer/SHA256SUMS` закрепляет нативные выгрузки и исходные байты обоих планов. `controller/recount.json` содержит пересчёт, а `controller/inputs` содержит управляемые квитанции, версии, лестницы и первичные ответы R9. В `controller/inputs-check.log` записана сверка с пересчётом.

Из корня репозитория в PowerShell. Для результата и копий входов создаётся отдельный каталог.

```powershell
$section218 = "target/od7-pipeline-075/section-218"
$section218Replay = "target/od7-pipeline-075/section-218-controller-replay"
New-Item -ItemType Directory -Path $section218Replay -ErrorAction Stop | Out-Null
$env:OD7_TESTER218_NATIVE = (Resolve-Path "$section218/issuer").Path
python -B -m unittest discover -s scripts/imap/od7-h4-prime/local218 -p test_controller218.py -v
python -B -m unittest discover -s scripts/imap/od7-h4-prime/local218 -p test_independent218.py -v
python -B scripts/imap/od7-h4-prime/local218/fixture218.py `
  --owner "$section218/issuer/owner.json" `
  --owner-sha256 3698a500798d5183fb4da8639eecbdab91e0c467ffac85a9869971f0bc2164ba `
  --output "$section218Replay/recount.json" `
  --inputs "$section218Replay/inputs"
```

Для повторной нативной выгрузки требуется Linux, Rust 1.94.0 и локальные зависимости. Фильтр ограничивает запуск тестами виртуального времени `od7_phase217`. Вход `owner-slots.txt` содержит 271 первичный слот в порядке ID партиций из обеих сохранённых карт §215.

```bash
set -eu
out="$PWD/target/od7-pipeline-075/section-218-rust-replay"
mkdir "$out"
export CARGO_TARGET_DIR="$out/build" CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_BUILD_JOBS=3
export HYDRACACHE_OD7_PHASE217_VIRTUAL_EXPORT="$out/native.json"
export HYDRACACHE_OD7_PHASE218_HANDOFF_EXPORT="$out/handoff.json"
export HYDRACACHE_OD7_PHASE218_OWNER_EXPORT="$out/owner.json"
export HYDRACACHE_OD7_PHASE218_OWNER_SLOTS="$(cat target/od7-pipeline-075/section-218/issuer/owner-slots.txt)"
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-r9 \
  --test hc2_daemon_process od7_phase217 -- --test-threads=1 --nocapture
```

Проверка оставляет допуск к нагрузке закрытым. Для отдельного решения нужны наблюдения размещения CPU/SMT, cgroup, часов и реального журнала, подтверждённый префикс, резерв места по томам и доказательство безопасного завершения с данными. L, R, запас бюджета и решение I5 остаются неопределёнными.
