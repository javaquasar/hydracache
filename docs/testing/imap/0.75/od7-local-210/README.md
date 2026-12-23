# §210 · Изолированный R9 и первичные квитанции D1

[Отчёт](../od7-read-refusal-analysis.md#od7-210) · [Результаты](verification.json) · [Привязки GET](bindings.csv) · [Архивный паспорт](passport.json) · [Следующий этап](../od7-h3-fixture-and-h2-process-plan.md#od7-210-next)

**Принята локальная реализация.** Три процесса минимальной сборки завершили шесть предварительных обменов. Это функциональная проверка. Величина R, стоимость регистрации, стоимость проб и бюджет I5 остаются неизвестными. В старых данных 18 из 18 контролей D1 отклонены. Значение `d1_p99_ns` в CSV описывает наблюдение. Для всех девяти привязок `local_p99_ns`, `budget_ns`, `margin_ns` и `verdict` в JSON пусты.

## Где искать результаты

Сохранён комплект `r9-d1-section-210-20261222`. В нём три ZIP и SHA256SUMS. Первый содержит журналы, отклонённые попытки, исходные команды и квитанции предварительного обмена, сжатый проверенный демон, хеши, пересчёты и отрицательные контроли. Второй содержит 1 727 файлов исходников и зависимостей рабочего дерева для сборки и анализа. Третий содержит документы. В архивы не включены тестовые закрытые ключи, временные хранилища и кэш Cargo. Нужна локальная копия зависимостей Cargo. Исходные данные §§189–191 берутся из трёх уже сохранённых архивов, их контрольные суммы записаны в `upstream.json`. Для §189 восстановить также каталоги распакованных попыток по [инструкции](../od7-local-189/REPLAY.md).

Локальный каталог результатов — `target/od7-pipeline-075/section-210`. Журналы `stable-*` относятся к последней проверке всех целей. `suite-*` относятся к библиотеке, `worker-*` к выбору режима демона. Последние прогоны обработчика уже включают обязательный хеш регистрации. `binary.sha256` относится к промежуточной сборке. Итоговый исполняемый файл определяет только `checked-server.sha256`. Хеш проверяется по распакованным байтам `checked-server.gz`.

## Повторение локальной проверки

В Linux использовались Rust 1.94.0 и Python с `hashlib.file_digest`. Системный диск был почти заполнен, поэтому сборки выполнялись в отдельном каталоге tmpfs. Это каталог артефактов компилятора. Использовать tmpfs для измерений журнала нельзя. Из корня репозитория в чистом каталоге результатов можно повторить следующие проверки. Команды не открывают официальную квалификацию.

```bash
set -eu
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_BUILD_JOBS=3
export CARGO_TARGET_DIR="$(mktemp -d /dev/shm/r9-check.XXXXXXXX)"
p=scripts/imap/od7-h4-prime/local210
d=docs/testing/imap/0.75/od7-local-210
s=target/od7-pipeline-075
o="$(mktemp -d)"
for f in ordinary od7-r9 od7-read-trace od7-r9,od7-read-trace; do
  args=()
  if [[ "$f" != ordinary ]]; then args=(--features "$f"); fi
  cargo +1.94.0 check --locked --offline -p hydracache-server --all-targets "${args[@]}"
  cargo +1.94.0 tree --locked --offline -p hydracache-server -e normal,build -f '{p} [{f}]' "${args[@]}" > "$o/features-$f.log"
  cargo +1.94.0 test --locked --offline -p hydracache-server "${args[@]}" --lib -- --test-threads=4
  if [[ "$f" == od7-r9* ]]; then
    cargo +1.94.0 test --locked --offline -p hydracache-server "${args[@]}" --bin hydracache-server -- od7_worker189
  fi
done
```

Для намеренной локальной проверки трёх процессов запускать только предварительный тест. Режим 02 использует демон тестовой сборки. Режим 03 повторно использует тестовую программу после отдельной сборки демона. Требуется один соответствующий исполняемый файл теста. Проверить хеш демона до и после работы. Не переносить старую регистрацию, порты или PID в повтор.

```bash
bin="$CARGO_TARGET_DIR/debug/hydracache-server"
OD7_R9_PREFLIGHT_EXPORT="$o/preflight-02" cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-r9 --test od7_r9_standalone standalone_r9_daemon_preflight -- --ignored --nocapture
python3 -B "$p/preflight210.py" "$o/preflight-02" --binary-sha256 "$(sha256sum "$bin" | cut -d' ' -f1)"
mapfile -t tests < <(find "$CARGO_TARGET_DIR/debug/deps" -name 'od7_r9_standalone-*' -type f -executable)
test "${#tests[@]}" -eq 1
cargo +1.94.0 build --locked --offline -p hydracache-server --bin hydracache-server --features od7-r9
sha256sum "$bin" > "$o/checked-server.sha256"
OD7_R9_PREFLIGHT_EXPORT="$o/preflight-03" "${tests[0]}" --exact standalone_r9_daemon_preflight --ignored --nocapture
sha256sum -c "$o/checked-server.sha256"
python3 -B "$p/preflight210.py" "$o/preflight-03" --binary-sha256 "$(cut -d' ' -f1 "$o/checked-server.sha256")"
```

Оба режима используют только локальные адреса и временные удостоверения. Временная папка контроллера должна быть новой. Сохранены три сообщения о готовности, регистрация, команда и три квитанции на каждую попытку. Сверяются шесть ID и тела обоих направлений. У проверки нет независимой метки публикации команды. Она не устанавливает стоимость проб, длительность оповещения об остановке или пригодность для S2.

## Повторный импорт без серверов

Следующий фрагмент использует только файлы. Сохранить исходные окончания строк. Запускать в Linux, поскольку историческая проверка сборки и журнала использует Linux-пути и модуль resource. Для проверки хешей сначала сверить SHA256SUMS. Ссылки на кампании 190 и 191 нужны только для независимой проверки D1.

```bash
mkdir -p "$o/d1-check"
python3 -B -m unittest discover -s "$p" -v
OD7_LOCAL_189_TEST_ARCHIVE="$s/section-189/unpacked/02" python3 -B -m unittest discover -s "$p/../local189" -p 'test_read*.py' -v
for n in 189 190 191; do
  case "$n" in
    189) leaf=local-d1-01 ;;
    190) leaf=attempt-01/local-d1-repeat ;;
    191) leaf=attempt-03/local-d1-repeat ;;
  esac
  pin=$(python3 -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["d1_inputs"][sys.argv[2]])' "$d/verification.json" "$n")
  python3 -B "$p/d1_210.py" "$s/section-$n/d1/$leaf" --completed-sha256 "$pin" > "$o/d1-check/receipts-$n.json"
done
passport=f456f795f1d3cc3c3f8b5001ec5d4bc5cbd0820290118e4ac6ff532894e402f8
for a in 04 05; do
  extra=()
  if [[ "$a" == 04 ]]; then disk=02; else disk=03; extra=(--large-only); fi
  python3 -B "$p/../local189/join.py" "$s/section-189" "$s/section-189/manifest-$a.json" --run "$a" --fsync "fsync-$disk" --other-fsync fsync-01 "${extra[@]}" > "$o/recount-$a.json"
  python3 -B "$p/join210.py" "$s/section-189" "$d/passport.json" --passport-sha256 "$passport" --attempt "$a" > "$o/joined-$a.json"
done
python3 -B "$p/verify_join210.py" "$d/passport.json" --passport-sha256 "$passport" "$s/section-189" "$o"
python3 -B "$p/independent210.py" "$s/section-189" "$o/joined-04.json" "$o/joined-05.json"
```

Ожидаются 12 тестов D1, 14 проверок архивных читателей, 22 отклонённые подмены основной привязки и 15 независимых. Первая версия независимого читателя не проверяла вложенную ссылку D1 целиком. После ревью проверяются все поля, их типы и принадлежность ячейке. В исходных квитанциях §189 отдельные статусы остановки остаются наблюдениями контроллера. Из совпадения рангов нельзя вывести причину остановки.

<a id="pilot"></a>
## Паспорт следующего этапа

[Опорные условия §208](../od7-local-208/READINESS.md) сохраняются. Перед будущим пилотом нужны одна закреплённая сборка для U/A/P, хеши исполняемых файлов, загрузка ОС, CPU и SMT, границы cgroup, размещение реакторов, генератора и трёх процессов, общие часы, R11, срок регистрации и журнал с резервом 64 МиБ. Сначала проверить отдельный источник аллокаций D1 и путь запуска S2. Прежний локальный барьер §189 в минимальной сборке отсутствует.

**Предложение владельцу.** Раздельно ограничить влияние регистрации U↔A и выдачи A↔P. До измерений выбрать пороги для p99 и CPU на завершение у генератора и участников и число повторов. Для обсуждения предложены два встречных обхода на сравнение, пределы роста 3% по p99 и 5% по CPU в каждом сопоставимом плече. Это новые проектные параметры стоимости, они не утверждены и не используются для допуска. Обязательные четыре соседние пары A/A ±5% и бюджет остаются независимыми. Для каждой группы выделять собственную регистрацию. При потерях, изменении темпа, росте остатка, пропущенной выдаче или остановке сохранять префикс. Три фазы на окно, лимит 32 на направление. Пилот 24/32 не разделяет регистрации с измерением стоимости.

Для multi-host сохранить полную задержку клиента и отдельно описать его положение. Решение владельца требуется до регистрации. Не вычитать процентили. Стенд, измерения, ON и публикация пока не разрешены.
