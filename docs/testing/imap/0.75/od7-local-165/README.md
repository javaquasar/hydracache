# OD-7 · §165 · Одно и два соединения на слот

17 декабря 2026 г. · [Выводы по-русски](RESULTS.md) · [Интерактивная сводка](overview.html) · [Основной отчёт](../od7-read-refusal-analysis.md#od7-local-165) · [Статус](../od7-pipeline-status.md#od7-status-165) · [Следующий шаг](../od7-h3-fixture-and-h2-process-plan.md#od7-165-next).

**Контроль воспроизводимости не пройден при обеих конфигурациях.** На одной и той же сборке проверены восемь независимых троек, все 60 фактически начатых фаз и шесть отказов при заполнении 1 024 мест. Архивы отказов сохранены. Для просмотра откройте `overview.html` локально в браузере. В нём доступны 30 блоков, 246 сочетаний блока и потока, семь парных сравнений. Все данные графика встроены.

| Файл | Содержание |
| --- | --- |
| [PROTOCOL.md](PROTOCOL.md) · [checks.json](checks.json) | Метод до старта, пины регистрации, тесты, сводка восьми архивов и SHA-256 |
| [connections.json](connections.json) · [calendar.json](calendar.json) | Ранги допуска, CPU, время, совокупные сравнения и частота выдачи |
| [sessions.json](sessions.json) | Физические сессии по поколениям и идентификаторам сокетов, прогрев, маршруты и успешные ответы |
| [matched.json](matched.json) · [sensitivity.json](sensitivity.json) | Семь общих префиксов и отдельная проверка первых 2 578 ID каждого запуска, выполненная после серии |
| [ranks.json](ranks.json) | Ранги и хвосты в разрезе слотов и соединений, перекрытие на одном ID |
| [windows.csv](windows.csv) · [resources.json](resources.json) | Сроки и исходы всех 60 фаз, CPU и накопленное ожидание потоков |
| [queues.csv](queues.csv) · [lanes.csv](lanes.csv) | 1 335 строк по слотам и 1 860 по отдельным соединениям |
| [stops.json](stops.json) | Независимый пересчёт занятых мест, последних 500 мс и дренажа на всех шести остановках |

Номера слотов, соединений, блоков и ID начинаются с нуля. F0 и F1 — фолловеры, лидер — слот 2. Поля `_ns` в наносекундах, `_ticks` при 100 Гц. В CSV строки `regular` покрывают последовательные интервалы выдачи. Последняя часть может быть короче. Строки `last500` охватывают последние 500 мс повторно. При суммировании выбирайте один вид строк. В `matched.json` для каждой стороны последовательно записаны остаток на входе, входы SDK, ответы и остаток на выходе. Пиковое число занятых разрешений генератора и число запросов внутри SDK могут отличаться.

## Архив и воспроизведение

Комплект `local-section-165-connections-20261217` содержит `diagnostics-165.zip`, `SHA256SUMS` и копии материалов для просмотра. Внешняя квитанция `verification.json` создаётся после восстановления отдельно от ZIP. В архиве сохранены пакет исходников §161, наложения rate01 и conn01, исполняемые файлы, первичные данные, привязки расписания, команды, журналы и читатели. Предыдущие серии включены в объёме, необходимом для контроля. Закрытые ключи исключены.

Из корня рабочего дерева выполнить в PowerShell с Python 3.12 или новее. Используйте новые короткие каталоги для каждой распаковки и пересчёта. Команды не запускают серверы.

```powershell
$kit = 'docs/testing/imap/0.75/od7-local-165'
$archive = '../od7-diagnostics-preserved/local-section-165-connections-20261217/diagnostics-165.zip'
$pin = (Get-Content -Raw -Encoding UTF8 (Join-Path $kit 'verification.json') | ConvertFrom-Json).archive.sha256
$restore = '../od7-r165'
$review = '../od7-v165'
python -B -X utf8 scripts/imap/od7-h4-prime/evidence.py $archive --sha256 $pin --out $restore
if ($LASTEXITCODE -ne 0) { throw 'Archive verification failed' }
$code = Join-Path $restore 'scripts/imap/od7-h4-prime/repeat/local/connections'
$work = Join-Path $restore 'target/od7-pipeline-075/section-165'
python -B -X utf8 "$code/replay.py" $restore $review
if ($LASTEXITCODE -ne 0) { throw 'Offline replay failed' }
python -B -X utf8 "$code/sensitivity.py" $work $review "$review/sensitivity.json"
if ($LASTEXITCODE -ne 0) { throw 'First-block check failed' }
python -B -X utf8 "$work/tester/stop_census.py" "$work/runs" "$review/stop-census-01.json"
if ($LASTEXITCODE -ne 0) { throw 'Stop census failed' }
Copy-Item -LiteralPath "$review/independent.json" -Destination "$review/audit-01.json" -ErrorAction Stop
python -B -X utf8 "$work/tester/cross_check.py" $review
if ($LASTEXITCODE -ne 0) { throw 'Cross-check failed' }
```

[Пересчёт](../../../../../scripts/imap/od7-h4-prime/repeat/local/connections/replay.py) сверяет девять публичных результатов с архивными. В `review-04` также находятся `independent.json` и файлы `-blocks.json`, `-flow.json`, `-lanes.json` по каждой позиции. Дополнительные сводки `sensitivity.json`, `stop-census-01.json` и `cross-check-01.json` соответствуют опубликованным `sensitivity.json`, `stops.json` и `calendar.json`. Для проверки графиков можно выполнить `node "$code/test_viewer.cjs" "$review/overview.html"`.

## Проверки и отказы инструментов

Прошли 6 нативных тестов и 38 проверок Python. До запуска отклонены 44 изменения данных и четыре недопустимых профиля. Сохранены ранний отказ установщика на текстовом якоре и ошибки первых читателей. В первом пересчёте одноимённый модуль был импортирован из другого каталога. Во втором отсутствовал статус остановки в сводке аудитора. Исправления относятся к чтению, первичные файлы не менялись. В третьем пересчёте ранги и баланс подтверждены. Четвёртый отдельно показывает частоту производителя и координатора. Повторных нагрузок после исправлений не было.
