# §183. Как повторить локальную проверку

Выполнять из корня репозитория в PowerShell. Нужны Python 3.11 или новее, дерево исходников этого этапа, локальные данные §183, закреплённые сборки и регистрации §182, входы §179 и ранее сохранённый архив §161. Входы рассчитаны на исходные относительные пути. Три ZIP §183 содержат материал этого этапа. Более ранние архивы хранятся отдельно. Список происхождения опубликованных данных находится в [inputs.csv](tables/inputs.csv).

Сначала проверить [контрольные суммы](SHA256SUMS) и [манифест](verification.json). Для восстановления из копии сверить внешний `SHA256SUMS`, затем `CONTENTS.sha256` каждого ZIP. Снимки четырёх изменяемых документов извлекать отдельно от текущего рабочего дерева. В ZIP пути отсчитываются от корня репозитория. При повторе использовать новый каталог вне исходной серии. Каждый следующий вызов выполнять только после нулевого кода возврата предыдущего.

```powershell
$tools = 'scripts/imap/od7-h4-prime/local183'
$data = 'target/od7-pipeline-075/section-183'
$out = 'target/od7-pipeline-075/replay-183-' + [guid]::NewGuid().ToString('N')
New-Item -ItemType Directory -Path $out
python -B -X utf8 "$tools/history.py" "$out/history"
python -B -X utf8 "$tools/exercise.py" "$out/stops" "$data/p/model-03" "$data/c1/full-02"
```

В [архивном пересчёте](tables/historical-summary.json) должны совпасть 52/60 по p99, 10/10 по CPU и все 119 операций в работе на границе. В [проверке остановок](tables/stops.json) ожидаются 88 отказов и две завершённые позиции, повторно открыть нельзя ни одну. Воспроизведение не выдаёт GET. Из файлов ELF читаются идентификаторы сборок и сверяются хеши.

## Повторное чтение и проверка решений

```powershell
$p = "$data/p/model-03"
$pm = "$data/p/matrix-03/summaries.json"
$c = "$data/c1/full-02"
$cm = "$data/c1/full-02-summary.json"
python -B -X utf8 "$tools/readback.py" P $p $pm "$out/readback-p"
python -B -X utf8 "$tools/certify.py" P $p $pm "$out/readback-p" "$out/cert-p"
python -B -X utf8 "$tools/readback.py" C1 $c $cm "$out/readback-c1"
python -B -X utf8 "$tools/certify.py" C1 $c $cm "$out/readback-c1" "$out/cert-c1"
python -B -X utf8 "$tools/c1_review.py" $c
```

[Читатель](../../../../../scripts/imap/od7-h4-prime/local183/readback.py) восстанавливает позиции из блоков. [Проверка решений](../../../../../scripts/imap/od7-h4-prime/local183/certify.py) связывает их с регистрацией, первичными записями, журналом и результатами контроллера. Сравнить `result.json` в двух каталогах `cert-*` с [P](tables/p-decision.json) и [C1](tables/c1-decision.json). Числа 180 и 144 включают значения p99 обоих плеч, в том числе калибровки. Условия допуска полных позиций считаются отдельно. В обеих сводках должны остаться `issued_gets = 0` и `execution_authorized = false`.

Подробности исходных форматов приведены в [P.md](P.md) и [C1.md](C1.md). Для положительной модели C1 использован явно выделенный раздел `c1_primary`. Дописывать его в прежние измерения нельзя. Для P при повторном расчёте полных позиций нужны исходные данные всех пяти коротких позиций.

## Регрессия

```powershell
python -B -X utf8 -m unittest discover -s "$tools" -p 'test_*.py' -v
python -B -X utf8 -m unittest discover -s 'scripts/imap/od7-h4-prime/local182' -p 'test_*.py' -v
```

Сопоставить результаты с [журналом 30 + 18 тестов](../../../../../target/od7-pipeline-075/section-183/coordinator/suite-01.log) и [независимой проверкой](../../../../../target/od7-pipeline-075/section-183/tester/REPORT.md). При расхождении сохранить новый каталог целиком. [Границы приёмки](REVIEW.md) · [Сводка](README.md)