# OD-7 · §169 · Комплект для автономной проверки

[Анализ](RESULTS.md) · [Интерактивная сводка](overview.html) · [Исходники и границы](CODE.md) · [Методика](PROTOCOL.md) · [Ревью](REVIEW.md) · [Контрольные суммы](checks.json) · [Квитанция восстановления](verification.json) · [OD-7](../od7-read-refusal-analysis.md#od7-local-169)

## Что открыть

- [Серии, роли, покрытие и причины отказа от привязки](inventory.json). Метки K и Kr относятся к калибровкам, C1 к последовательной выдаче, L и T к исходным paced-сериям, Lr и Tr к повторным.
- [Суммы и ранги](stages.csv), [две стороны HTTP](coverage.csv), [все группы I/O](io.csv), [отдельные окна T](T-windows.csv). Время в нс. Единицы счётчиков и формулы приведены в [методике](PROTOCOL.md).
- [Проект следующего измерения](../../../../../scripts/imap/od7-h4-prime/repeat/local/message_progress/experiment/README.md) и [план §6.1.3к](../od7-h3-fixture-and-h2-process-plan.md#od7-169-next). Диагностическая реализация и нагрузки не выполнялись.

## Где лежат полные данные

Каталог рядом с репозиторием — `od7-diagnostics-preserved/local-section-169-h6-progress-20261217`. В нём лежат `diagnostics-169.zip`, внешний `SHA256SUMS`, документы и таблицы для чтения. Квитанция проверки архива записывается рядом с ним по окончании распаковки. Сведения о второй копии даны только при подтверждённом чтении. Внутренний файл `SHA256SUMS` перечисляет отдельные элементы архива. Для просмотра страницы достаточно открыть локальный HTML. Внешние зависимости отсутствуют.

В распаковке пути заданы от её корня. В `target/od7-pipeline-075/section-169` находятся манифест входов, сверка с частями §156, исходный срез документов, результаты и журналы. Папка `stages-02` содержит поштучные интервалы в сжатых CSV и списки пятёрок контролей. В `inbound-01` сохранены оба направления каждого GET фолловера, включая неподходящие окна. В `combine-02` находится сводка. В `tester` сохранена независимая проверка TSV, в `developer` — синтетические записи и результаты CLI. Журналы предыдущих попыток сохранены. Буферы повторной распаковки не нужны для чтения комплекта.

В комплект входят семь первичных архивов H6, передаточные квитанции, семь журналов GET и четыре исходных журнала I/O, исходники измеренных сборок и проверенные таблицы §168. Восстановление исходных T выполняется отдельно по [комплекту §168](../od7-local-168/README.md). Поштучные значения T12/6 для клиента отсутствуют и в новом комплекте.

## Повторить без стенда

Проверить внешний SHA-256 по [квитанции](verification.json), распаковать в отдельный короткий путь и работать из корня распаковки. Понадобятся Python 3.11 или новее со стандартной библиотекой и Node.js для последней проверки HTML. Выходы создаются в новом каталоге, повтор с тем же именем не перетирает результаты. Зафиксировать ненулевой выход и остановить пересчёт при первой ошибке.

```powershell
$code = 'scripts/imap/od7-h4-prime/repeat/local/message_progress'
$out = 'replay-169-01'
New-Item -ItemType Directory -Path $out -ErrorAction Stop | Out-Null
python -B -X utf8 "$code/verify/independent.py" --output "$out/independent.json"
python -B -X utf8 "$code/verify/check_registry.py" "$out/independent.json"
python -B -X utf8 "$code/stages.py" "$out/stages" "$out/independent.json"
python -B -X utf8 "$code/inbound.py" "$out/inbound"
python -B -X utf8 "$code/combine.py" "$out/stages" "$out/inbound" "$out/combine"
python -B -X utf8 -m unittest discover -s "$code" -v
python -B -X utf8 -m unittest discover -s "$code/verify" -v
python -B -X utf8 -m unittest discover -s "$code/experiment" -v
Copy-Item -LiteralPath "$out/stages/stages.csv" -Destination "$out/combine/stages.csv"
python -B -X utf8 "$code/viewer.py" "$out/combine" "$out/overview.html"
node "$code/test_viewer.cjs" "$out/overview.html"
```

Сравнивать хеши из `replay.outputs` квитанции до добавления копии stages.csv в combine. У страницы отдельный хеш в checks.json. У разных версий сжатия возможны отличия контейнера gzip, тогда дополнительно сравнить распакованные CSV. В контрольной среде все 48 файлов совпали побайтно. Вся работа с архивами выполнялась локально.
