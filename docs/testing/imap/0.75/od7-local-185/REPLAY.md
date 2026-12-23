# §185 · Как повторить проверку

Восстановить в отдельной копии рабочего дерева файлы с исходными относительными путями. Сверить SHA‑256 архивов и их внутренние списки. Нужны предыдущие материалы §§175c, 179–184, в частности исходный S2, квитанция comparison-e-c1-1, контракты фаз, контроллеры и распакованные файлы сборок. [Входы §184](tables/inputs184.json) · [Результаты повторов](tables/c1-verification.json)

Использовать Python 3.13 со стандартной библиотекой из корня репозитория. Все выходы должны быть новыми. При остановке сохранить неполный результат и журнал. Повторные команды ниже читают уже созданные входы. Изменять исходный комплект для повтора не требуется.

```powershell
$tools = 'scripts/imap/od7-h4-prime/local185'
$data = 'target/od7-pipeline-075/section-185'
python -B "$tools/common.py" "$data/analysis/s2-new"
python -B "$tools/controls.py" "$data/analysis/stop-new"
python -B "$tools/test_c1_readback.py" -v
python -B "$tools/c1_readback.py" "$data/c1/bundle-01" "$data/c1/replay-new.json"
$index = '78ea8127bbbdd6e7e6cd353e9abb68c9abeda85b69b821b2c1a71eddade8d348'
python -B "$tools/p_readback.py" --source "$data/p/fixture-01" --out "$data/p/p-new" --offline-fixture --expected-index-sha256 $index
$forecast = "$data/p/forecast-controls-01"
$prefix = 'a0b2937da2fb2247943da1ac081f1117750e40d19fc77c60becb6b4f34af9470'
$sample = '1650675b6420994ce7a4a11560e778a8669cc350fb5f44bd22525377b688ba51'
python -B "$tools/p_forecast.py" --short-source "$forecast/short-only" --short-index-sha256 $prefix --storage "$forecast/storage-positive.json" --storage-sha256 $sample --out "$data/p/forecast-new" --offline-fixture
python -B "$tools/summary.py" "$data/p/p-new" "$data/c1/replay-new.json" "$data/analysis/join-new"
```

[Сверить 408 фаз](tables/format-phases.csv) и [58 плеч](tables/format-arms.csv) по SHA‑256. Для независимого чтения использовать [команды тестировщика](../../../../../target/od7-pipeline-075/section-185/tester/REPORT.md). Детали формирования и негативные проверки приведены в [P](P.md) и [C1](C1.md). Описанные команды не запускают генератор нагрузки и не могут выдать разрешение стенду.
