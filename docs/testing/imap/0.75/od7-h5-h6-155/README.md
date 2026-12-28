# OD‑7 §155. Офлайн-анализ H5/H6

Принят ретроспективный пересчёт закрытой серии H4 source-06. Независимая проверка воспроизвела четыре отчёта CLI, 65 строк Linux №27 и результаты 46 тестов. Исход серии сохраняется. Позиции 21 и 27 имеют статус `not_admitted`, позиции 30–33 — `unissued`. Прямое сравнение GET A/B для этой серии заблокировано. Эталонный генератор не выбран, квалификация не проводилась. [§155](../od7-read-refusal-analysis.md#h5-h6-offline) · [Следующий план](../od7-h3-fixture-and-h2-process-plan.md#h5-h6-next)

## Выборка и результаты

Для C1, Tokio и Linux взято по одному маркированному плечу B из позиций 15, 20 и 25. В каждом плече четыре блока 1, 2, 4 и 7 и 49 152 owner GET 128 Б. Хвост включает 491 строку строго после ближайшего ранга p99, то есть после 48 661-й позиции в порядке длительности от плана до `primary.reply`. При равной длительности сохраняются идентичности строк по блоку и ID. Двенадцать немаркированных пар A/A охватывают отдельно 1 179 648 GET.

| Наблюдение | C1 | Tokio | Linux |
| --- | ---: | ---: | ---: |
| p99 от плана до ответа, мкс | 923,554 | 7 688,610 | 7 554,211 |
| GET фолловеров в хвосте из 491 | 480 | 320 | 351 |
| Первый однозначный следующий poll в пределах 200 мкс до decode | 0 | 474 | 479 |
| Минимум превышений 888 мкс от SDK до reply после вычитания верхней границы задержки после poll ответа | 360 | 13 886 | 7 213 |

У всех 491 хвостовых GET каждого режима с фиксированным темпом нижняя граница интервала после серверного poll ответа до decode составляет больше половины времени от плана до ответа. Из 479 Linux GET со следующим poll в окне у 343 совпали плановый и фактический отступы +13 ID, у 136 — +15. Сопоставление велось внутри блока и поколения соединения по границам смещения часов. Для расчёта времени до освобождения сессии использовано завершение предыдущего dispatch. Момент готовности байтов, тип кадра HTTP/2 и факт или время TCP ACK остаются неизвестными. [Сводка по интервалам](summary-data.json) · [Доли по хвосту](tail-shares.json)

У C1 ReadIndex составляет больше половины длительности у 473 GET из 491. В пересчёте на тех же ID подстановка медианы ReadIndex пяти ближайших сопоставимых запросов того же владельца и блока оставляет 29 превышений для reply и done. Порог 888 мкс, как и 877 мкс, взят из исторического сравнения. На 49 152 строки 491 — допустимое число превышений в этой проверке чувствительности. Подстановка описывает фиксированный след. Возраст снимка readiness и ответ, завершивший кворум, не наблюдались. [Пересечения с непривязанным ReadIndex и повторы heartbeat](integration.json)

В паре Linux №27 без меток описательный срез 7 мс дал 458 совпадений выше порога, 27 A-only и 38 B-only по обоим часам. У всех 65 расхождений ID первого следующего SDK-старта на том же endpoint совпал между плечами, с отступом +15. В медленном плече ответ следовал за этим стартом в пределах 100 мкс, в быстром приходил до него. У Tokio №21 такое сочетание при паузе свыше 7 мс в обоих плечах наблюдалось у 1 из 50 расхождений. Близость к последнему старту у Tokio встречается также на соседних endpoint. [A/A и контроль по обоим соседним endpoint](controls.json) · [65 строк Linux №27](linux-27-discordant.jsonl)

## Файлы комплекта

| Файл | Содержание |
| --- | --- |
| [offline-scope.json](offline-scope.json) | Замороженные входы, выборка, окна и исторические пороги |
| [summary-data.json](summary-data.json) | Сводка H5/H6 и A/A, SHA‑256 четырёх выходов CLI |
| [controls.json](controls.json) | Немаркированные контрольные плечи, окна следующих стартов |
| [tail-shares.json](tail-shares.json) | Доли интервала после poll ответа и ReadIndex по хвостовым ID |
| [integration.json](integration.json) | Сопоставление повторных heartbeat и пересечений с непривязанными интервалами |
| [linux-27-discordant.jsonl](linux-27-discordant.jsonl) | 65 несовпадений Linux №27 на срезе 7 мс |
| [verification.json](verification.json) | Квитанция проверки комплекта |
| [archive-sha256.txt](archive-sha256.txt) | Копия описи внешнего архива §155 |
| [SHA256SUMS](SHA256SUMS) | Контрольные суммы файлов этого каталога |

## Архивы и восстановление входа

Внешний архив §155 находится в `../od7-diagnostics-preserved/ax42-section-155-h5-h6-offline-20261215` относительно корня проекта. Пакет `01-analysis-and-replays.zip` содержит исходники в `sources/scripts/imap`, результаты и журналы прогонов, `coordinator-01` и `coordinator-02/all-marks.ndjson`. В `02-independent-checks.zip` сохранены отчёт и проверки `tester-01`, в `03-acceptance.zip` — `reviewer-01` и приёмка. В трёх ZIP сверено 233 файла и 664 518 628 Б. Пути внутри пакетов отсчитываются от `target/od7-pipeline-075/h5-h6`.

Следующие команды проверяют файлы комплекта, внешнюю опись и внешние пакеты. Перед запуском проверяется также сам файл `verify_archives.py`. Для сравнения с рабочим деревом H5/H6 добавьте `--compare-to`. В [локальных правилах Git](../.gitattributes) отключено преобразование переводов строк только для комплектов §§154–155. Описи проверяют исходные байты, включая окончания строк.

```powershell
$kit = 'docs/testing/imap/0.75/od7-h5-h6-155'
$archive = (Resolve-Path -LiteralPath '../od7-diagnostics-preserved/ax42-section-155-h5-h6-offline-20261215').Path
Get-Content -LiteralPath "$kit/SHA256SUMS" | ForEach-Object {
    $expected, $name = $_ -split '  ', 2
    if ((Get-FileHash -LiteralPath "$kit/$name" -Algorithm SHA256).Hash -ne $expected) {
        throw "SHA-256 mismatch: $name"
    }
}
$inventorySha = 'd6061ba96402f627c968b1dcc44695380032321a1c17f6c3ca7a15fb015d23de'
foreach ($file in @("$kit/archive-sha256.txt", "$archive/SHA256SUMS")) {
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $inventorySha) {
        throw "Archive inventory SHA-256 mismatch: $file"
    }
}
$verifierSha = '6d50de0cb0d4c0885d62dd1136998d917968443f5a767e28e209f53c76544d4a'
if ((Get-FileHash -LiteralPath "$archive/verify_archives.py" -Algorithm SHA256).Hash -ne $verifierSha) {
    throw 'Archive verifier SHA-256 mismatch'
}
python -I -B "$archive/verify_archives.py" --root $archive
if ($LASTEXITCODE -ne 0) { throw 'Archive verification failed' }
```

```powershell
python -I -B "$archive/verify_archives.py" --root $archive --compare-to 'target/od7-pipeline-075/h5-h6'
if ($LASTEXITCODE -ne 0) { throw 'Archive comparison failed' }
```

Для пересчёта требуется отдельное дерево исходных данных H4 с реестром `controller.json`, `coordinator-02/summary-data.json` и проверенными tar и JSON блоков. Обычно оно находится в `target/od7-pipeline-075/h4-ax42`. Если этого дерева нет, проверьте семь внешних ZIP §154 и извлеките их в новый пустой каталог по инструкции §154, исключая из каждого ZIP его собственный `CONTENTS.sha256`. Передайте анализаторам путь к восстановленному `h4-ax42`. [Проверка и восстановление H4](../od7-ax42-154/README.md#archive-integrity)

## Воспроизведение четырёх отчётов

Выполните из корня проекта в PowerShell 7 с Python 3.11 или новее. Каталог результатов получает новое имя при каждом запуске. Для запуска по исходникам из внешнего пакета укажите в `$scripts` путь к извлечённому `sources/scripts/imap`. Для восстановленного входа измените `$h4`. Проверка читает локальные данные, запуск нагрузки на AX42 для неё не требуется.

```powershell
$kit = 'docs/testing/imap/0.75/od7-h5-h6-155'
$scripts = 'scripts/imap'
$h4 = 'target/od7-pipeline-075/h4-ax42'
$scope = "$kit/offline-scope.json"
$manifest = 'docs/testing/imap/0.75/od7-ax42-154/archive-sha256.txt'
$out = "target/od7-h5-h6-replay-$([guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory -Path $out -ErrorAction Stop | Out-Null

python -B -m unittest discover -s $scripts -p 'test_od7_h[56]*.py' -v
if ($LASTEXITCODE -ne 0) { throw 'Regression tests failed' }

python -B "$scripts/od7_h5_bounds.py" --h4-root $h4 > "$out/od7_h5_bounds.json"
if ($LASTEXITCODE -ne 0) { throw 'od7_h5_bounds failed' }
python -B "$scripts/od7_h5_h6.py" --h4-root $h4 > "$out/od7_h5_h6.json"
if ($LASTEXITCODE -ne 0) { throw 'od7_h5_h6 failed' }
python -B "$scripts/od7_h6_path.py" --h4-root $h4 > "$out/od7_h6_path.json"
if ($LASTEXITCODE -ne 0) { throw 'od7_h6_path failed' }
python -B "$scripts/od7_h5_aa.py" --h4-root $h4 --scope $scope --archive-manifest $manifest --output-dir "$out/aa"
if ($LASTEXITCODE -ne 0) { throw 'od7_h5_aa failed' }
```

Ожидаются 46 тестов без пропусков и код 0 от каждого CLI. Сравните четыре новых JSON по `files.<имя>.sha256_lf` из сводки. Для сравнения замените CRLF на LF при вычислении хеша, сохраняя всё остальное, включая завершающий перевод строки. Файлы результатов остаются на диске в исходном виде. Сгенерированный JSONL сравнивается побайтно с копией комплекта.

```powershell
$expected = (Get-Content -LiteralPath "$kit/summary-data.json" -Raw -Encoding utf8 | ConvertFrom-Json).files
$outputs = @{
    od7_h5_bounds = "$out/od7_h5_bounds.json"
    od7_h5_h6 = "$out/od7_h5_h6.json"
    od7_h6_path = "$out/od7_h6_path.json"
    od7_h5_aa = "$out/aa/summary.json"
}
$sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    foreach ($name in $outputs.Keys) {
        $text = Get-Content -LiteralPath $outputs[$name] -Raw -Encoding utf8
        $lfBytes = [System.Text.Encoding]::UTF8.GetBytes($text.Replace("`r`n", "`n"))
        $digest = [BitConverter]::ToString($sha256.ComputeHash($lfBytes)).Replace('-', '').ToLowerInvariant()
        if ($digest -ne $expected.$name.sha256_lf) { throw "SHA-256 LF mismatch: $name" }
        "$name $digest"
    }
} finally {
    $sha256.Dispose()
}
if ((Get-FileHash -LiteralPath "$out/aa/linux-27-discordant.jsonl" -Algorithm SHA256).Hash -ne
    (Get-FileHash -LiteralPath "$kit/linux-27-discordant.jsonl" -Algorithm SHA256).Hash) {
    throw 'Linux A/A rows differ'
}
```
