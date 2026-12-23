# §188 · Хранение и воспроизведение

Комплект `r9-i5-section-188-20261221` сохранён локально с копированием на NAS. Файл `SHA256SUMS` в комплекте содержит внешние хеши ZIP. В каждой части есть собственный `CONTENTS.sha256`. Перед чтением сверить имена, число файлов и все внутренние хеши. Два первых архива проверены повторным чтением с NAS. Окончательная внешняя квитанция хранения комплекта ведётся отдельно от архива.

| Часть | Содержание |
|---|---|
| 01-runs-controls-and-builds.zip | Первичные файлы, промежуточные отказы, скрипты проверки, журналы, тестовые бинарники в gzip, контрольные ряды и подмены регистраций |
| 02-source-and-analysis.zip | Изменённые исходники и опорные манифесты, повторный анализ после §186, его скрипт, сценарии и контрольные суммы |
| 03-documents-and-verdicts.zip | COMPAT, отчёт, оба плана, статус и комплект документации §188 |

Исходное дерево `885302834` содержит ранее внесённые изменения. Часть 02 дополняет это дерево и не является автономной поставкой. Ранний `before.zip` сохранён во время параллельного начала работ и уже содержит черновик I5. Для итоговой версии использовать опись исходников при закрытии. Временные ключи TLS не переносятся.

## Повторное чтение

Из текущего рабочего дерева при наличии распакованной части 01, Python 3 и новых путей вывода. Нужна итоговая схема попыток 04 и 05. Старая попытка 03 не содержит привязки каждой фазы к регистрации. Отрицательные прогоны нельзя использовать в бюджете.

```powershell
$base = 'target/od7-pipeline-075/section-188'
$src = 'scripts/imap/od7-h4-prime/local188'
python -B -X utf8 "$src/r9.py" "$base/tls-05" "$base/repeat-05"
python -B -X utf8 "$src/i5_cells.py" "$base/timer/native-03" --native-control --local-r9-replay "$base/repeat-05/replay.json" --output "$base/repeat-i5.json"
python -B -X utf8 "$base/coordinator/audit-timer-03.py" tls-04 tls-05
python -B -X utf8 -m unittest discover -s "$src" -p 'test_*.py' -v
```

## Отдельная локальная сборка

В Linux использовались Rust 1.94.0, `--locked --offline`, отключённая отладочная информация тестового профиля и отдельный каталог сборки. Из корня репозитория в чистых каталогах результатов на машине разработчика можно выполнить эти команды. Нативная выдача к стенду в них не включена.

```bash
export CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_INCREMENTAL=0
cargo +1.94.0 test --locked --offline -p hydracache-server --lib
cargo +1.94.0 test --locked --offline -p hydracache-server --lib --features od7-read-trace
OD7_R9_LOCAL_EXPORT="$PWD/target/repeat-local-r9" cargo +1.94.0 test --locked --offline -p hydracache-server --lib --features od7-read-trace od7_r9_window::tests -- --include-ignored --nocapture --test-threads=1
HYDRACACHE_I5_NATIVE_TEST_OUTPUT="$PWD/target/repeat-local-i5" cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --test hc2_daemon_process i5_ -- --nocapture --test-threads=1
cargo +1.94.0 clippy --locked --offline -p hydracache-server --features od7-read-trace --lib --test hc2_daemon_process -- -D warnings
```

На локальном транспорте занятость направления зависит от планирования ОС. При отказе сохранить попытку целиком. Для повтора использовать отдельную регистрацию и каталог, не продолжать неполный ряд. Никаких внешних адресов и постоянных учётных данных для контрольных тестов не требуется.
