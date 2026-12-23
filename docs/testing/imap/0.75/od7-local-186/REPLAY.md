# §186 · Повтор без сетевой выдачи

В отдельной рабочей копии восстановить оригинальные относительные пути и пустые каталоги из трёх ZIP `controller-observations-section-186-20261221`. Проверить SHA‑256 каждого архива и его `CONTENTS.sha256`. Зависимости — предыдущие комплекты, включая исходник S2, квитанцию comparison-e-c1-1 из §175c, сборки и регистрацию §184, короткие примеры P и C1 §185. [Источники](tables/inputs.json)

## Только повторное чтение

Из корня репозитория в PowerShell 7 с Python 3.13 прочитать сохранённый комплект. Значение хеша сверить с [внешним манифестом](verification.json). Переоткрытие не создаёт вторую заявку.

```powershell
$tools = 'scripts/imap/od7-h4-prime/local186'
$data = 'target/od7-pipeline-075/section-186/analysis'
$pin = '4bf0975a4403d77dbc571c59107a8f6f8ed911681abbca33d1d2ba0a64a654be'
python -B "$tools/controller.py" reopen "$data/trial-01" --ledger-sha256 $pin
python -B "$tools/faults.py" "$data/fault-new" "$data/trial-01" $pin
python -B "$tools/prefixes.py" "$data/prefix-new" "$data/trial-01" $pin
```

[Проверка описи и сборок](../../../../../scripts/imap/od7-h4-prime/local186/proof.py) · [Контроллер](../../../../../scripts/imap/od7-h4-prime/local186/controller.py) · [Отказы](../../../../../scripts/imap/od7-h4-prime/local186/faults.py) · [Префиксы](../../../../../scripts/imap/od7-h4-prime/local186/prefixes.py)

## Новая локальная выборка

Использовать новое имя `trial-NN`. Подготовка создаёт семь независимых заявок без права запуска. Linux считывает только собственные процессы и параметры ОС. Перед продолжением каждой команды проверить код завершения предыдущей. Сохранить выведенный хеш журнала отдельно от содержимого попыток.

```powershell
$trial = "$data/trial-02"
python -B "$tools/controller.py" prepare $trial
wsl.exe -d Ubuntu -- python3 -B "$tools/sample.py" $trial
$ledgerHash = python -B "$tools/controller.py" finish $trial
python -B "$tools/controller.py" reopen $trial --ledger-sha256 $ledgerHash
```

[Сбор наблюдений](../../../../../scripts/imap/od7-h4-prime/local186/sample.py) использует WSL Ubuntu и Python 3.12. При прерывании публикации допустимо повторить `finish` для того же неизменённого комплекта до появления итогового журнала. После публикации нужен `reopen` с внешним хешем. При потере части экспортированных файлов остановить обработку и сохранить остаток без подстановки нулей.

Общий тест запускается командой `python -B -m unittest discover -s scripts/imap/od7-h4-prime/local186 -v`. Для тестов нужен доступный временный каталог. В сохранённом прогоне TMPDIR, TEMP и TMP процесса тестирования указывали на отдельную папку внутри каталога результатов. [Результаты сверки](REVIEW.md)
