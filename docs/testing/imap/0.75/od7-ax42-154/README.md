# OD‑7 §154. Диагностика H4 на AX42

Reviewer и координатор приняли диагностическую серию source-06 и решение о недопуске paced owner GET A/B. Завершены 30 из 34 зарегистрированных позиций, проверены 2 121 728 измерительных ID. Пустые A/A прошли 8/8 и допустили четыре пустых A/B. GET A/A прошли 4/4 у C1 и по 3/4 у Tokio и Linux. Позиции 21 и 27 сохранены со статусом `not_admitted`, позиции 30–33 — `unissued`. [Отчёт, §154](../od7-read-refusal-analysis.md#h4-ax42-diagnostic) · [Все шесть метрик по парам и пороги](summary-data.json)

<a id="files-and-scope"></a>
## Файлы и границы

| Файл | Содержание |
| --- | --- |
| [protocol-01.json](protocol-01.json) | Предрегистрация, порядок пар, критерии допуска |
| [netem-readback-01.json](netem-readback-01.json) | Правило проверки квантования 100 мкс в 99 968 нс на направление |
| [summary-data.json](summary-data.json) | Побайтовая копия итогового пересчёта coordinator-02, включая SHA-256 и все 34 позиции |
| [archive-sha256.txt](archive-sha256.txt) | Побайтовая копия описи семи внешних ZIP и двух файлов проверки |
| [SHA256SUMS](SHA256SUMS) | Контрольные суммы файлов этого комплекта |

Закрытое дерево от корня проекта находится в `target/od7-pipeline-075/h4-ax42`. Исходные парные tar и их проверенные копии лежат в `controller-01/campaign-source-06/attempts/<id>/archive/` относительно этого дерева. Native JSON блоков находится в `data/evidence/` внутри каталога архива пары. `tester-02/REPORT.md` описывает независимую проверку, `derived-01/summary.md` и `derived-01/derived.json` содержат CPU и интервалы по ID, а `controller-01/CLOSEOUT.md` и `controller-01/finalization-06/cleanup.json` описывают закрытие. Отдельные технические остановки 04/05 доступны как архивные записи. Для проверки итогового решения достаточно закрытой серии.

В native JSON сохранены 2 712 120 событий выбранных типов. В квитанциях писателя учтены 4 296 746 строк до фильтрации. Полные TSV были временными и очищены контроллером. Метки дают наблюдения gRPC и сервера, точные моменты передачи TCP неизвестны. Readiness установлена на границах фаз. Счётчики CPU user/system доступны раздельно по фазам, переключения контекста совпавших TID доступны за разгон и суммарно за окно с дренажом.

<a id="archive-integrity"></a>
## Архив и целостность

Семь ZIP хранятся вне сборочного дерева в `../od7-diagnostics-preserved/ax42-section-154-h4-20261215` относительно корня проекта. Подтверждены 2 529 из 2 529 файлов. SHA-256 внешней описи — `f801a53c34f0fbf4cb18f5d01030df6b04f10cb9136d6db283e7018e1f4f74bf`. ZIP и ELF остаются во внешнем архиве. Для проверки из корня проекта нужен PowerShell и Python 3.11 или новее.

```powershell
$kit = 'docs/testing/imap/0.75/od7-ax42-154'
$archive = (Resolve-Path '../od7-diagnostics-preserved/ax42-section-154-h4-20261215').Path
Get-Content -LiteralPath "$kit/SHA256SUMS" | ForEach-Object {
    $expected, $name = $_ -split '  ', 2
    if ((Get-FileHash -LiteralPath "$kit/$name" -Algorithm SHA256).Hash -ne $expected) {
        throw "SHA-256 mismatch: $name"
    }
}
$expected = 'f801a53c34f0fbf4cb18f5d01030df6b04f10cb9136d6db283e7018e1f4f74bf'
foreach ($file in @("$archive/SHA256SUMS", "$kit/archive-sha256.txt")) {
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $expected) {
        throw "SHA-256 mismatch: $file"
    }
}
python -I -B "$archive/verify_archives.py" --root $archive
```

При наличии рабочего дерева данных можно дополнительно запустить ту же команду с `--compare-to target/od7-pipeline-075/h4-ax42`. Если сохранились только ZIP, после проверки извлеките их в свежее пустое дерево с подкаталогом `target/od7-pipeline-075/h4-ax42`. Пути внутри ZIP отсчитываются от этого подкаталога. Из каждого ZIP исключите его собственный `CONTENTS.sha256`, одноимённые списки остаются внутри архивов. Следующие команды выполняются из корня такого дерева или исходного репозитория.

<a id="closed-campaign-replay"></a>
## Автономный пересчёт закрытой серии

Команды читают локальные файлы и печатают результаты. Для полного пересчёта по ID достаточно первой команды. Вторая сопоставляет уже выполненные независимые расчёты. Следующие две восстанавливают границы readiness, RTT и ранги Linux A/A №2. Последняя проверяет закрытый реестр, его пакетные связи и допуск по замороженному анализатору.

```powershell
$h4 = 'target/od7-pipeline-075/h4-ax42'
$controller = "$h4/controller-01"
python -I -B "$h4/coordinator-02/recheck.py"
python -I -B "$h4/coordinator-02/compare_tester.py"
python -I -B "$h4/coordinator-02/readiness_recheck.py"
python -I -B "$h4/coordinator-02/rank_by_member.py" get-linux-aa-2
python -I -B "$h4/checker-01/frozen-06/od7_verify_h4_ax42.py" `
    --campaign "$controller/campaign-source-06" `
    --protocol "$h4/coordinator-01/protocol-01.json" `
    --registration "$controller/registration.json" `
    --build-directory "$controller/final-build-06-verified/data" `
    --passport "$controller/passport-06.json" `
    --launcher-preflight "$controller/preflight-source-06/preflight.json"
```

В полном отчёте анализатора ожидаются `status=not_admitted`, `qualification=false` и четыре `unissued`. Подключение к стенду и запуск сохранённых ELF для пересчёта не требуются. Полный список прежних проверок приведён в `checker-01/OFFLINE-REPLAY.txt`. OD‑7 сохраняет `closure=open`.
