# OD-7 §176 · Почему часть Linux GET остаётся медленной

18 декабря 2026 г. · [Открыть интерактивный разбор](tables/overview.html) · [OD-7](../od7-read-refusal-analysis.md#od7-176) · [Приёмка](REVIEW.md) · [Следующий опыт](../od7-h3-fixture-and-h2-process-plan.md#od7-176-next)

**Что установлено.** При серии запросов к одному фолловеру очередной GET стартует примерно через 573 мкс, ответы возвращаются с медианным интервалом 654–662 мкс. К пятому запросу медиана времени SDK вырастает с 769 до 1 207 мкс. Пятые и последующие GET дают 888 из 1 964 хвостов при доле 1,47% всех запросов. Зависимость видна в обоих порядках сравнения и отдельно в A/A.

**Что ещё требует проверки.** У 321 медленного GET на старте уже завершились все более ранние обращения к тому же владельцу. Для 288 из них время планового старта попадает в узкие окна с периодом 750 мс. Такой же период у опроса здоровья с ReadIndex. В чистых архивах нет меток опроса. Есть и другие периодические задачи. Проверка нового порядка выдачи и локализация по серверным событиям требуют разных опытов.

## Как читать результаты

В [обзоре](tables/overview.html) можно переключать сравнение и A/A, смотреть число хвостов и размер группы. Реестр 321 относится только к сравнению E. Для просмотра 33 остаточных случаев отберите старты вне окон. Файл работает локально без сетевых запросов.

| Вопрос | Первичные разрезы и проверки |
|---|---|
| Откуда взялся хвост | [Задание](PROTOCOL.md), [прошлая публикация](../od7-local-175d/README.md), [плечи](tables/arms.csv), [блоки](tables/blocks.csv), [границы](tables/boundaries.csv), [проверка равенств](tables/time-bounds.csv) |
| Что значит «без перекрытия» | [Состояние при старте](tables/states.csv), [старты во время ответа](tables/isolation.csv), [первичные счётчики](tables/no-same.csv), [все 321](tables/residual-321.csv), [33 вне окон](tables/outside-33.csv) |
| Почему важны длинные серии | [Сводка](tables/steps.csv), [темп](tables/cadence.csv), [длины серий](tables/streaks.csv), [порядки](tables/runs.csv), [глубина](tables/depth.csv), [времена](tables/timing.csv) |
| Насколько устойчив период | [Методика](PERIODS.md), [центры](tables/centers.csv), [экспозиция и контроли](tables/periods.csv), [пары без обучения](tables/lag.csv), [пары по блокам](tables/lag-blocks.csv), [позиции](tables/phase-roles.csv) |
| Как избежать двойного счёта | [Непересекающиеся группы](tables/partition.csv), [все 1 995 ID из объединения двух хвостов E](tables/tail-ids.csv), [сверка 11 784 SDK-хвостов](agreement.json) |
| Что проверять следующим | [Предложение](tables/order.json), [полная перестановка](tables/order.csv), [гипотезы](../od7-hypothesis-verification-plan.md#od7-hypotheses-176) |

Для идентификации GET используйте вместе `name`, `block` и `id`. Внутри каждой попытки блоки нумеруются с нуля. Коды `same` и `other` в таблице ID считают незавершённые вызовы непосредственно на старте. В группировках `state=other` исключает активный вызов тому же владельцу. `empty` исключает все активные вызовы на старте. `later_same` и `later_other` считают последующие старты строго до ответа. Для 321 случая пересечение за весь интервал есть всегда. Отбор по всему интервалу зависит от самой длительности ответа.

Время в полях `*_ns` дано в наносекундах. Сопоставлять фазы между процессами по абсолютному значению нельзя. Позиция 5 в сводных разрезах включает всю оставшуюся часть серии. В `partition.csv` сначала объединяйте строки с `inside=1`, затем выделяйте три группы вне окон. Присутствие в окне не доказывает конкретный механизм задержки.

## Что сохранено

Комплект `linux-tail-section-176-20261218` содержит четыре ZIP и общий `SHA256SUMS`. Каждый ZIP имеет свой `CONTENTS.sha256`. Исходные копии §175г сохранены отдельно. Публичный [список хешей](SHA256SUMS) относится к этому каталогу. [Проверка воспроизведения](verification.json) также связывает скрипты, четыре документа и восстановленные результаты.

| Часть | Содержимое |
|---|---|
| `01-inputs.zip` | 111 входных файлов. Архивы 12 попыток Linux, исходные квитанции, реестры, контрольные таблицы и основной протокол |
| `02-readers.zip` | Читатели и тесты, независимый анализатор, методика проверки периода и исходники измеренной сборки |
| `03-timelines.zip` | Временные шкалы всех ID, фазы, пересчёт групп, независимые результаты |
| `04-report.zip` | Документы, таблицы для просмотра, перестановка, оставшиеся скрипты, журналы проверок и сохранённые ошибки |

## Повтор без стенда

Проверенная среда — Python 3.13.7, NumPy 2.4.6 и pandas 3.0.3. Сверить общий SHA-256 и каждую запись по манифесту своей части. В пустом каталоге восстановить файлы из частей 01 и 02 с исходными относительными путями. Хранить два манифеста отдельно. Из части 04 добавить только `overview.py` и `propose_order.py` в каталог читателей. Выходные файлы 03 и 04 оставить в другой копии для сравнения. Ниже команды PowerShell из корня восстановления. При любом ненулевом коде остановить проверку.

```powershell
$l = 'scripts/imap/od7-h4-prime/clean/tail176'
$a = 'target/od7-pipeline-075/section-175c'
$o = 'target/od7-pipeline-075/section-176'
$t = 'docs/testing/imap/0.75/od7-local-175d/tables'
function Invoke-Od7ArchiveReader {
    python -B -X utf8 @args
    if ($LASTEXITCODE -ne 0) { throw '§176 reader failed' }
}
Invoke-Od7ArchiveReader "$l/test_verify_inputs.py"
Invoke-Od7ArchiveReader "$l/test_timeline.py"
Invoke-Od7ArchiveReader "$l/verify_inputs.py" $a $t "$o/verified.json"
Invoke-Od7ArchiveReader "$o/tester/audit176.py"
Invoke-Od7ArchiveReader "$o/tester/crosscheck176.py"
Invoke-Od7ArchiveReader "$l/timeline.py" $a $t "$o/timeline"
Invoke-Od7ArchiveReader "$l/compare_ids.py" "$o/timeline" "$o/tester/sdk_tails.csv" "$o/join"
Invoke-Od7ArchiveReader "$l/periods.py" $a "$o/timeline" "$o/phase"
Invoke-Od7ArchiveReader "$l/summarize.py" $o "$o/tables"
Invoke-Od7ArchiveReader "$l/controls.py" $o "$o/controls"
Invoke-Od7ArchiveReader "$l/propose_order.py" "$a/s2-175c-be/attempts/comparison-e-linux-1/archive/evidence.tar.gz" "$o/proposal"
New-Item -ItemType Directory -Path "$o/view" -ErrorAction Stop | Out-Null
Get-ChildItem -LiteralPath "$o/tables","$o/controls","$o/proposal" -File |
    Copy-Item -Destination "$o/view" -ErrorAction Stop
Invoke-Od7ArchiveReader "$l/overview.py" "$o/view"
```

[Проверка входов](../../../../../scripts/imap/od7-h4-prime/clean/tail176/verify_inputs.py) и [шкалы](../../../../../scripts/imap/od7-h4-prime/clean/tail176/timeline.py) используют исходные квитанции. [Поиск периода](../../../../../scripts/imap/od7-h4-prime/clean/tail176/periods.py) и [контроли](../../../../../scripts/imap/od7-h4-prime/clean/tail176/controls.py) доступны раздельно. Сравнить 60 выходных хешей из `restore.files` в [verification.json](verification.json), затем все 35 файлов `view` с записями `tables/` из [SHA256SUMS](SHA256SUMS). Выход `verified.json` в исходных материалах хранится как `developer/verified-inputs-02.json`.

[Алгоритм перестановки](../../../../../scripts/imap/od7-h4-prime/clean/tail176/propose_order.py) сначала минимизирует число перемещённых позиций, затем сумму смещений. В пределах раунда сохраняется порядок каждого владельца. 11 971 позиция осталась на месте, 272 сдвинулись на одну и 45 на две. Изменились и другие соседства, в частности число вторых GET у F1 снизилось на 45. Прогноза нового p99 по этой перестановке нет.
