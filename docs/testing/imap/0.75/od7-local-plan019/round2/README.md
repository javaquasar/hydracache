# PLAN-019 · Первый круг доработки

HEAD `a8bb622f94c7d067e295bfaba7e06b3f0a99799c`. [Патч этого круга](round2.patch) применяется поверх совокупного патча этапа 2. [Совокупный патч](combined.patch) включает оба этапа и этот круг. [Сверка патчей и SHA-256](patch-audit.log).

На исходном варианте диагностическое утверждение вывело тип оставшегося пакета. Во всех четырёх отказах это `MsgAppend 2->3` с `term=2`, `commit=7`, одной записью и пустым контекстом. Подтверждение от узла 1 уже позволяло завершить PUT. Обработка оставшейся репликации до независимого GET проверяет каждый пакет на отсутствие третьего ReadIndex. [Исходные прогоны](repro-summary.log) · [40 повторов для каждой роли и сборки](repeat-summary.log) · [16 повторов всей выборки PLAN-019](repeat-all-plan019-summary.log).

Источники привязки M3 — порядок участников фиксированной заготовки и их файлы `processes/<member>/node-identity.json`. Валидатор сверяет обе записи полномочий с ожидаемым Raft ID и проверяет однозначность по всему набору строк. `member_raft_nodes` сохраняет ожидаемые ID в порядке слотов. Без независимой привязки синтетическая трасса с последовательной заменой уникального ID неотличима по этим строкам от корректной. При отказе до выдачи строка не содержит снимка полномочий и подтвердить её Raft ID по содержимому строки невозможно. [Синтетические примеры и ожидаемые вердикты](m3-trace-examples.json).

## Независимое воспроизведение

1. Сверить SHA-256 и применимость итогового патча. На рабочем дереве с доработкой `git apply --check --reverse -- docs/testing/imap/0.75/od7-local-plan019/round2/combined.patch` проверяет обратную применимость без изменения файлов.
2. Собрать `cargo +1.94.0 test --locked --offline -p hydracache-server --lib --no-run` и повторить с `--features od7-read-trace`. В каждой сборке взять путь `Executable` из вывода. Запустить команду ниже по 40 раз для обоих имён, проверяя код выхода и `1 passed` в каждом запуске. [Команды сборки](repeat-default-build.log) · [Сборка с трассой](repeat-trace-build.log).
3. Повторить остальные локальные выборки по командам в начале их логов. [Результаты и коды выхода](verification-summary.log).
4. Порученные Claude Linux-проверки выполнить на этом же совокупном патче. Команда для синтетических тестов валидатора приведена ниже. Запуск длительного M3 для мутаций не нужен.

```powershell
foreach ($testName in @('plan019_direct_refresh_leader', 'plan019_direct_refresh')) {
    $exactName = "imap_value_plane::tests::epoch_reply::route_tests::$testName"
    for ($run = 1; $run -le 40; $run++) {
        $result = & $testExe $exactName --exact --nocapture --test-threads=1 2>&1
        if ($LASTEXITCODE -ne 0 -or ($result -join "`n") -notmatch '1 passed; 0 failed; 0 ignored') {
            $result
            throw "$testName failed on run $run"
        }
    }
}
```

```sh
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
```
