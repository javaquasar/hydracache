# §168. Независимый разбор кода и обмена Raft в T12

17 декабря 2026 г. · Архивный анализ по §6.1.3з. Только локальные файлы. Нагрузок и изменений продукта нет.

**Главный результат.** В сравнении блоков 5 и 6 T12 одновременно растянулись обмен по пересылке и раунд heartbeat. Замедление затронуло и локальные чтения лидера. У фолловера добавляется обмен с лидером, а каждое ожидание блокирует начало следующего вызова на том же потоке HC/2. Увеличение длительности этих обменов при последовательной обработке объясняет нехватку завершений в T12. Наиболее вероятный общий участок для проверки — продвижение внутренних HTTP-сообщений и задач сетевого ввода-вывода между обработчиками Raft. Какая доля приходится на планирование, приём, сериализацию, транспорт или работу самих меток, архив не определяет. Тот же рисунок клиентской очереди в U/V/R/C допускает иные внутренние причины.

## 1. Какой код прочитан

Ветка `docs/0.75-od7-latency-budget`, основание `885302834d581280b0369402110bcd20e64b230f`. Рабочее дерево содержит изменения. Для проверки измеренного кода использованы `docs/testing/imap/0.75/od7-local-162/checks.json`, `target/od7-pipeline-075/section-161/source-plain-04/source-lock.json` и `target/od7-pipeline-075/section-162/buffer03-overlay.json`. Все T05–T12 используют buffer03. Проверены SHA-256 исходного пакета `711eb9dbd4ae011c8f45ef764e24a0d4cf7811283e73227cfbe9db05439d6712`, наложения `f6f73771f68dda825af77b65b1c88ebdf81f1149ff8968e5940186e4722382fd` и каждого из 19 его файлов. Оба варианта записи меток есть в одной сборке. T12 использует legacy.

Ссылки ниже даны относительно корня репозитория. Номера относятся к текущим исходникам, за ними указаны другие номера измеренной версии там, где существенно. В `crates/hydracache-server/src/grid_host.rs` код совпал побайтно с исходным пакетом и не заменялся наложением. `Cargo.lock:2062–2065` фиксирует опубликованный hydra-raft версии 0.7.0-hydra.1. У локального архива пакета совпал хеш `49f7952f61c570872042314db56023c89e8757475c2f6473616be64429af1cae`. Файлы `vendor/raft/src/raft.rs`, `vendor/raft/src/read_only.rs` и `vendor/raft/src/raw_node.rs` совпадают с ним после приведения переводов строк к LF.

| Событие | Текущий код | Место в buffer03 и смысл |
| --- | --- | --- |
| Начало и конец обработки HC/2 | `crates/hydracache-server/src/hc2.rs:616–673` | 651–707. Метки 685/687 вокруг await dispatch. До следующего чтения этого потока требуется ещё передать ответ в канал. |
| Передача и опрос ответа | `crates/hydracache-server/src/hc2.rs:385–407,450–455` | 433 после резервирования места и байтов перед send, 487 при получении gRPC из канала. Опрос не доказывает отправку байтов. Он может пересечься со следующей обработкой. |
| Владелец и его проверка | `crates/hydracache-server/src/imap_hc2_route.rs:245–264,340–386` | У локального владельца ветка 370–371 ведёт к read_at_proven. Передача самого GET другому владельцу была бы отдельным вызовом call_owner. Здесь пересылается управляющее сообщение Raft. |
| Выдача и ожидание запроса | `crates/hydracache-server/src/imap_owner_read.rs:167–245,371–427` | 225, 235 и 379–440. Привязка контекста к generation/correlation записана после получения доказательства. Отправка начинается через 404 одновременно с ожиданием доказательства в select. Успешный кворум допускает незавершённую отправку отдельному участнику. |
| begin | `crates/hydracache-cluster-raft/src/read_index.rs:84–161` | 143/146. Контекст создан, проверены полномочия, вызван raw_node.read_index, сформированы сообщения через drain_ready, блокировка снята. Выхода в сеть ещё не было. |
| send_started, send_finished, send_cancelled | `crates/hydracache-cluster-raft/src/od7_read_trace.rs:262–296` и `crates/hydracache-server/src/grid_host.rs:2037–2104,2234–2270` | 437/439, 452/456, 468/472. Начало до формирования HTTP-запроса, конец при возврате send_http или при уничтожении наблюдателя. Успешный HTTP-статус не подтверждает завершение кворума. |
| step | `crates/hydracache-cluster-raft/src/lib.rs:1425–1476` | 1469/1476. Метка после reserve, step, drain, постановки выделенного трафика и освобождения mutex. Внутренние lock_ns, step_ns и ready_ns измерены отдельно. Это не время приёма сокетом. |
| Первый read_state | `crates/hydracache-cluster-raft/src/lib.rs:2620–2656` и `crates/hydracache-cluster-raft/src/read_index.rs:474–494` | apply_ready с 2629, запись 493/496 до окончания обработки Ready. Поэтому на узле-инициаторе read_state может предшествовать step по тому же входящему ответу. |
| applied и index_done | `crates/hydracache-cluster-raft/src/read_index.rs:496–539` и `crates/hydracache-server/src/imap_owner_read.rs:407–426` | 533/536 перед отправкой в oneshot на 543. Условие applied_index ≥ index при тех же полномочиях. Вторая метка после возобновления ожидания, ветка 421 в imap_owner_read. |
| Чтение значения | `crates/hydracache-server/src/imap_owner_read.rs:252–367` и `crates/hydracache-cluster-raft/src/read_index.rs:228–267` | Очередь партиции, затем блокировка применения Raft, перепроверка полномочий, эпохи, владельца и префикса, поиск до истечения исходного срока. apply_lock измеряет захват и получение снимка, сама метка после действия. |

В обеих формах записи время берётся до получения блокировки регистратора. В измеренном `od7_read_trace.rs` это строки 73 и 297. Поэтому для разных задач порядок строк файла может расходиться с порядком времён, а время работы регистратора может влиять на следующий интервал. В T12 нет отдельных событий H6 с однозначным номером решающего ACK, началом передачи HTTP, получением декодированной оболочки и привязкой начала часов к внешним часам. Возможности H6 описаны в `crates/hydracache-cluster-raft/src/od7_h6_trace.rs:76–89,425–525`. Их наличие в коде не создаёт этих фактов в T12.

## 2. Где образуются очереди

1. **Один поток HC/2.** Ожидание ReadIndex входит в последовательную обработку данного потока. Во время ожидания обработчик не начинает следующую команду. Ожидающие на стороне SDK могут находиться на разных этапах до dispatch. Число ожидающих SDK нельзя приравнивать к длине очереди Raft.
2. **Инициатор.** `crates/hydracache-server/src/imap_owner_read.rs:396–403` передаёт исходящие сообщения прямо в `send_raft_messages_with_diagnostics` в `crates/hydracache-server/src/grid_host.rs:1130–1188`. Сообщения сгруппированы по адресату, на каждого ставится задача JoinSet. Внутри одного пакета порядок сообщений одному адресату сохраняется. Очередь read_transport на этом шаге не используется.
3. **Входящий Raft.** `crates/hydracache-cluster-raft/src/lib.rs:566–579,1375–1423` и `crates/hydracache-server/src/grid_host.rs:4191–4222`. До изменения состояния условно резервируется место на весь пакет Ready через try_reserve. При отсутствии места обработка возвращает ошибку, блокирующего ожидания свободного места здесь нет. Контекстные heartbeat в ответ на MsgReadIndex, ответы на heartbeat и MsgReadIndexResp сдаются в отдельную очередь до HTTP-подтверждения входящего запроса. Для обычных сообщений действует прямой путь. Резервирование возможно и без последующей отправки.
4. **Рабочая задача.** `crates/hydracache-server/src/grid_host.rs:74–75,1210–1252` задаёт 64 места в канале и до 16 задач пакетов, каждая далее создаёт отдельные задачи адресатов. Задержка до запуска, ожидание готовности ввода-вывода, обработка входящего сообщения и HTTP-ответ работают на общем для узла grid runtime с одним worker, см. строки 164–173, 275–318, 569–675. Это относится к обработке входящих служебных сообщений и их ответам. Первоначальная отправка ReadIndex создаётся в контексте вызывающей задачи. Общий worker обслуживает также периодический drive и health, см. строки 792–824 и 2900–2955. Для T действует раздельное размещение grid-потоков по `scripts/imap/od7-h4-prime/repeat/local/run.py:107–127`. Назначение разных логических процессоров само по себе не измеряет задержки планирования.
5. **Кворум и префикс.** `vendor/raft/src/raft.rs:2104–2130,2372–2402,2854–2869` и `vendor/raft/src/read_only.rs:89–128`. В Safe лидер добавляет контекст и свой голос, рассылает heartbeat. Когда получен кворум для некоторого контекста, `vendor/raft/src/raft.rs:1853–1866` освобождает весь префикс до него. Для локального чтения выпускается ReadState, для пересланного — MsgReadIndexResp. Повторный heartbeat может нести последний ожидающий контекст, см. строки 920–925. После изменения состава также возможен пересмотр кворума, см. строки 2711–2727. Первая строка step для ACK с исходным контекстом не определяет, какой ACK разрешил конкретное чтение.
6. **Независимые пределы.** `crates/hydracache-cluster-raft/src/read_index.rs:18–20,95–109,379–472` ограничивает число ожидающих контекстов величиной 256 и хранит пересланные запросы на лидере до одной секунды с проверкой истечения. Это отдельные величины от 64/16 транспортных пакетов и 1 024 мест генератора. `crates/hydracache-server/src/imap_owner_read.rs:26,187` ограничивает ожидание чтения 500 мс и поступившим сроком. В T12 не измерена глубина внутренней очереди MPSC и не доказано её переполнение.

## 3. Независимый контроль T12

В четырёх блоках по 4 059 вызовов. В блоках 0, 3 и 5 взяты исходные ID 0–4058 с проверкой расписания, владельца, поколения и номера вызова. В блоке 6 использованы все успешные серверные цепочки, включая дренаж. Сквозные клиентские пары для него не восстанавливались. По слотам 1 365, 1 348 и 1 346 цепочек в каждом блоке. Проверены хеш архива, все внутренние файлы и полнота границ выгрузки.

Каждая длительность получена на часах одного процесса. Для разности длительностей двух процессов требуется одинаковый ход монотонных часов. Смещение начал в формулы не входит. Разложение арифметическое. Все значения в таблицах — средние в мкс на контекст, с округлением. Это не доли p99.

- **W** от begin до первого read_state на инициаторе.
- **A** от begin до send_started для MsgReadIndex на том же фолловере.
- **B** от step для MsgReadIndex до send_started для MsgReadIndexResp на лидере при совпадающем контексте и направлении.
- **R = W − A − B** объединяет прямой и обратный пути вне B. В нём остаются работа регистратора, кодирование и приём, очереди исполнения, ввод-вывод и часть обработки. По отдельности направления не разрешены.

| Блок | F0 W | F0 A | F0 B | F0 R | F1 W | F1 A | F1 B | F1 R | Лидер W |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 560,806 | 8,970 | 275,475 | 276,361 | 563,849 | 8,488 | 273,196 | 282,166 | 261,430 |
| 3 | 765,565 | 11,595 | 371,819 | 382,150 | 766,329 | 11,796 | 375,037 | 379,496 | 356,932 |
| 5 | 533,713 | 7,991 | 273,073 | 252,649 | 529,491 | 7,641 | 271,278 | 250,572 | 251,932 |
| 6 | 1 804,581 | 27,471 | 876,526 | 900,584 | 1 793,068 | 24,972 | 847,673 | 920,423 | 1 035,125 |

На обоих фолловерах вместе B и R дают свыше 98% прироста W между блоками 5 и 6. Все R неотрицательны. В блоке 6 у входящего MsgReadIndex на лидере средние lock + step + ready равны 27,608 и 26,816 мкс для запросов F0 и F1. На обратном входе MsgReadIndexResp у фолловеров аналогичные суммы равны 31,120 и 30,901 мкс. Вторая сумма захватывает работу после первой read_state. Нельзя вычитать её целиком из R. Этими интервалами сложно объяснить рост R на 648 и 670 мкс. Зафиксированы четыре и шесть отмен исходящей передачи MsgReadIndex в блоке 6 при наличии успешного доказательства. Это допустимо по select ожидания.

### Что происходило с heartbeat

В B у F0/F1 от step запроса до первой отправки heartbeat прошло 26,0/25,7 мкс в блоке 5 и 53,2/58,5 в блоке 6. От этой отправки до первого step ответа с тем же контекстом на лидере прошло 223,2/221,8 и 782,5/779,1 мкс. Этот второй интервал может выходить за B. У 8+8 из 2 713 контекстов в блоке 5 и у 86+149 в блоке 6 отправка ответа на чтение началась раньше этой отметки ACK. Если ограничить интервал сверху началом отправки ответа на чтение, средние составят 222,4/220,9 и 754,9/741,3 мкс. Это описание порядка зарегистрированных событий. Число таких инверсий не равно числу доказанных продвижений по другому ACK.

Дополнительно выбраны контексты с двумя исходящими heartbeat, двумя step ответов и однозначной цепочкой у узла, чей ACK отмечен первым на лидере. Время раунда измерено от send_started heartbeat именно этому узлу до step его ACK. Внутренний зазор — от step полученного heartbeat на этом узле до send_started его ACK. Время обработки — сумма lock + step + ready двух входящих сообщений, heartbeat и ACK. Остаток — разность раунда, зазора и обработки. Отсутствуют отрицательные остатки и отрицательные зазоры.

| Блок и инициатор | Контексты | Раунд | Внутренний зазор | Обработка | Остаток |
| --- | ---: | ---: | ---: | ---: | ---: |
| 5 F0 | 1 355 | 207,046 | 24,187 | 14,885 | 167,973 |
| 5 F1 | 1 343 | 208,534 | 23,760 | 14,768 | 170,006 |
| 6 F0 | 1 353 | 714,460 | 47,463 | 32,992 | 634,004 |
| 6 F1 | 1 341 | 730,927 | 46,252 | 29,875 | 654,800 |

Число исключённых повторных рассылок по контексту — 15 и 19 соответственно. В проверенной группе основная часть роста раунда остаётся за пределами измеренных локальных таймеров и зазора перед ответом. Доля передачи по сети в этом остатке неизвестна. Выбранный ACK мог прийти уже после решения по другому контексту, поэтому этот контроль нельзя добавлять к W или считать критическим путём каждого GET.

## 4. Варианты и проверяемые условия

**Сначала исчерпать записи.** Сопоставить B, R и первые heartbeat на всех позициях T05–T12, с разделением профилей записи, позиций, блоков, нагрузки, коротких всплесков и дренажа. Для каждой позиции сверить близкие по расписанию быстрые и медленные вызовы того же слота. Различать рост медианы обслуживания, редкие паузы и время до dispatch. При росте только после poll проверять доставку и клиента. Увеличение двух обменов при спокойных локальных таймерах поддерживает гипотезу о задержке продвижения внутренних сообщений. Если рост есть только в legacy, сначала исследовать наблюдателя. На рядах без серверных событий такое разложение недоступно.

**Минимальный следующий эксперимент при нехватке архива.** Только после допуска отдельно проверить цену ограниченной выборки меток на одной диагностической сборке. Использовать привязку контекста и номера подтверждения из `crates/hydracache-cluster-raft/src/od7_h6_trace.rs:425–525`. Дополнить моментами бронирования, передачи и извлечения пакета, начала задачи отправителя и продвижения HTTP на принимающей стороне. Хранить номер пакета, адресата по слоту, источник времени, принадлежность к действующему сроку, размер и занятые места, отрицательные случаи и пропуски. Зафиксировать интервал возможных смещений часов. Отдельно сопоставить время готовности задачи с её следующим poll. Ложное совпадение при повторном heartbeat, перестановке, чужом поколении или изменении состава должно отвергаться. Только первый этап — проверка влияния наблюдателя при прежнем A/A. Пока он не пройден, нельзя оценивать эффект изменения продукта.

| Возможное изменение после решения владельца | Условие выбора и ожидаемый признак | Риск и отрицательная проверка |
| --- | --- | --- |
| Единственный адресат пакета обрабатывается в уже выделенной задаче пакета без второго JoinSet. Только `spawn_read_transport_worker`, общий цикл отправки одному адресату вынести из `send_raft_messages_with_diagnostics` в `crates/hydracache-server/src/grid_host.rs:1130–1188,1210–1252` | Малый объём. Сначала доказать существенный простой между запуском пакета и первым poll дочерней задачи. Должен сократиться именно этот участок. По текущим зазорам для ACK ожидаемый потенциал ограничен. | Не отправлять в критической секции Raft или внутри входящего HTTP. Сохранить резерв, границы 64/16, порядок внутри пакета, диагностику ошибок и закрытие. Отмена HTTP после приёма пакета не отменяет ответ. Два адресата и медленный сосед проверяются отдельно. |
| Разделить фоновые задачи и транспорт на grid runtime либо скорректировать размещение задач, один фактор за опыт | Средний или высокий объём. Выбирать при подтверждённом ожидании готовой задачи, связанном с конкуренцией на worker. Сначала сравнить состояние очереди исполнения и привязку потоков. Подтверждение — снижение задержки до poll и обоих обменов при том же спросе. | Риск изменения порядка и зависимостей задач, нагрузки CPU, shutdown и свежести readiness. Не менять период 750 мс, срок, порядок применения или поколение владельца. Проверить остановку с активной отправкой, потерю кворума и задержку контрольных задач. |
| Выделить для управляющего обмена отдельный пул HTTP с прежними настройками в `crates/hydracache-server/src/grid_host.rs:2037–2104,2234–2313` | Только после подтверждения ожидания общего пула или конкуренции с другой нагрузкой. Измерить ожидание выдачи соединения и получения готового ответа. В чистом GET чужая нагрузка на пул не установлена. | Рост числа соединений и стоимости TLS, перераспределение конкуренции. Нужен прежний контроль проверки узла, доверия, сроков и отказов, сравнение числа соединений, CPU и выдачи при той же карте. |

Распараллеливание HC/2 в одном потоке меняет порядок, конкуренцию и поведение отмен. Второе соединение уже не устранило остановки §165. Увеличение ёмкостей нельзя обосновать по числу ожидающих SDK. Кеширование доказательств, обход ReadIndex и переход к lease не допускаются. Объединение доказательств запросов потребовало бы отдельного доказательства корректности по `docs/adr/0024-imap-quorum-backed-read-barrier.md:20–48`.

### Задание исполнителю и тестировщику

1. Исполнитель анализирует только архивы. Исходная проверка — повторить суммы §163 и разложение в разделе 3. Ожидание — 4 059 независимых серверных цепочек в каждом из четырёх префиксов с нулём пропущенных связей внутри выбранного набора. Пропущенные клиентские привязки T12/6 сохранить. Затем распространить проверку на доступные полные T по каждому режиму. Записать хеши, знаменатели, исключения, исходы и расхождения.
2. Тестировщик читает первичные строки отдельно. Негативные контроли — дубликат контекста, неправильный маршрут MsgReadIndexResp, повторный ACK, перемешанный порядок строк, неверное поколение, искусственная попытка связать T12/6 с клиентскими ID. Отдельно сверить signed остатки, границы и дренаж. Сырые архивы не менять.
3. Только при отдельном разрешении на реализацию кандидат проходит локальные тесты Safe ReadIndex, отмены, нагрузки на канал и сохранности доказательства. Доступные целевые команды приведены ниже для будущего этапа, здесь они не запускались. Изменения в `grid_host.rs` должны быть изолированы друг от друга. Два вмешательства одновременно не сравнивать.
4. Стоп при нарушении корреляции или неизменности входа, пропуске обязательного свидетельства, выдаче значения без свежего кворума, потере сообщения при отмене или неполной проверке A/A. Сохраняются четыре полных пары, допуск ±5%, контроль CPU, 64 МиБ, бюджет, 1 024 места генератора, исходная карта, COMPAT, ADR-0024 и MAX_READ_WAIT 500 мс.

```text
cargo test --locked --offline -p hydracache-cluster-raft --test read_index_075
cargo test --locked --offline -p hydracache-server --test imap_read_barrier_075
cargo test --locked --offline -p hydracache-server --lib read_transport_worker
cargo test --locked --offline -p hydracache-server --lib read_reply_
cargo test --locked --offline -p hydracache-server --lib read_control_http_ack
cargo test --locked --offline -p hydracache-server --lib coalesced_read_reply
```

## 5. Повторить независимый расчёт

Из корня дерева с архивами передать следующий блок на стандартный ввод `python -B -X utf8 -` с включёнными проверками assert. Используются только архив T12 и ведомость §162. Это отдельный читатель без импорта исходного анализатора. Для локальных чтений лидера returned в коде равен read_state. Счётчик beforeACK в этом случае ожидаемо отличен от нуля, поскольку метка step следует после выпуска ReadState. В таблицах про пересылку используются только слоты 0 и 1. Вариант с добавленными проверками расписания и маршрутов воспроизвёл весь вывод до байта.

```python
from pathlib import Path
import hashlib, json, tarfile
from collections import Counter, defaultdict
from statistics import mean

directory = Path("target/od7-pipeline-075/section-162/runs")
source = Path("docs/testing/imap/0.75/od7-local-162/checks.json").read_bytes()
assert hashlib.sha256(source).hexdigest()=="2f40c33a5c10597d6775a69a3c59103c3f3d9b17708953bc2f387ba1877641f0"
checks = json.loads(source)
receipt = next(r for r in checks["cases"] if r["tag"] == "t12-server-legacy")
path = directory / (receipt["tag"] + ".tar.gz")
sha = lambda b: hashlib.sha256(b).hexdigest()
assert sha(path.read_bytes()) == receipt["sha256"]
blocks, raw = {}, {}
with tarfile.open(path) as tar:
    digests = {key: value for value, key in
               (line.split("  ", 1) for line in tar.extractfile("SHA256SUMS").read().decode().splitlines())}
    assert len(digests)+1 == len(tar.getnames()) == receipt["files"]
    for p, h in digests.items():
        data = tar.extractfile(p).read()
        assert sha(data) == h
        if p.startswith("evidence/block-"):
            block = json.loads(data)
            if block["marked"]:
                marks = block["server_marks"]["receipts"]
                assert all(r["dropped"] == 0 for r in marks)
                measurement = block["measurement"]
                mapping = measurement["request_identities"]
                prefix = {r["id"]: (r["owner_slot"], r["endpoint_slot"], r["scheduled_ns"])
                          for r in measurement["phase"]["attempts"]
                          if r["id"]<4059 and not r["issue"] and not r["primary"]["issue"]}
                if not blocks:
                    canonical = prefix
                assert prefix == canonical and set(prefix)==set(range(4059))
                assert all(a==b for a,b,t in prefix.values())
                if mapping is not None:
                    assert not mapping["repeated_stages"]
                    calls = [r for r in mapping["rows"] if r["id"]<4059]
                    assert len(calls)==4059 and {r["id"] for r in calls}==set(prefix)
                    assert all(r["generation"]==75001+prefix[r["id"]][0] for r in calls)
                selected = None if mapping is None else {(str(v["generation"]), str(v["correlation"]))
                            for v in mapping["rows"] if v["id"] < 4059}
                assert (selected is None) == (block["index"] == 6)
                assert selected is None or len(selected)==4059
                blocks[block["index"]] = (marks, selected)
        if p.endswith("/od7-read-trace.tsv"):
            raw[int(p.split("/")[1][-1])] = data
assert sorted(blocks) == [0,3,5,6]
offset = [0]*3
for b, (marks, selected) in sorted(blocks.items()):
    chains, ids = defaultdict(lambda: defaultdict(list)), {}
    seen=set()
    for i, end in enumerate(marks):
        n = end["total_file_bytes"]
        lines = raw[i][offset[i]:n].splitlines()
        assert len(lines)==end["written"]
        offset[i] = n
        for line in lines:
            ts, ev, ctx, *fields = line.decode().split("\t")
            if ev == "h2_get_read_index_context":
                assert int(fields[0]) == 75001+i
                if selected is None or tuple(fields[:2]) in selected:
                    assert fields[2] not in ids and tuple(fields[:2]) not in seen
                    seen.add(tuple(fields[:2]))
                    ids[fields[2]] = i
            if ev in ("begin", "read_state", "step", "send_started", "send_cancelled"):
                name = fields[0] if ev in ("step", "send_started", "send_cancelled") else ""
                chains[ctx][i,ev,name].append((int(ts), fields))
    assert selected is None or seen==selected
    assert Counter(ids.values()) == {0:1365,1:1348,2:1346}
    groups = defaultdict(lambda: defaultdict(list))
    counts = defaultdict(Counter)
    # Raft member mapping inferred only from the wire direction of a local send.
    nodes = {}
    for ctx, slot in ids.items():
        name = "MsgReadIndex" if slot != 2 else "MsgHeartbeat"
        for _,fields in chains[ctx][slot,"send_started",name]:
            assert nodes.setdefault(slot,fields[1]) == fields[1]
    assert len(set(nodes.values()))==3
    for ctx, i in ids.items():
        g,c = groups[i],counts[i]
        rows = chains[ctx]
        def times(slot, ev, kind=""):
            return sorted(t for t, _ in rows[slot,ev,kind])
        def one(slot, ev, kind=""):
            stamp, = times(slot,ev,kind)
            return stamp
        start = one(i,"begin")
        state = one(i,"read_state")
        assert state>=start and rows[i,"begin",""][0][1][0]==("true" if i==2 else "false")
        g["W"].append(state-start)
        hb = times(2,"send_started","MsgHeartbeat")
        ack = times(2,"step","MsgHeartbeatResponse")
        c["HB counts "+str(len(hb))] += 1
        c["ACK counts "+str(len(ack))] += 1
        if i!=2:
            outer = one(i,"send_started","MsgReadIndex")
            accepted = one(2,"step","MsgReadIndex")
            returned = one(2,"send_started","MsgReadIndexResp")
            for slot,ev,kind,route in (
              (i,"send_started","MsgReadIndex",(i,2)), (2,"step","MsgReadIndex",(i,2)),
              (2,"send_started","MsgReadIndexResp",(2,i)), (i,"step","MsgReadIndexResp",(2,i))):
                ((ts,ff),) = rows[slot,ev,kind]
                assert ff[1:3]==[nodes[j] for j in route]
                if ev=="step":
                    assert ff[3]=="true"
                    g["inbound_total_"+kind].append(sum(map(int,ff[4:7])))
            assert start<=outer<=state and accepted<=returned and hb and ack
            g["A"].append(outer - start)
            g["B"].append(returned - accepted)
            g["R"].append((state - outer) - (returned - accepted))
            c["negative R"] += g["R"][-1] < 0
            c["cancel"] += len(times(i,"send_cancelled","MsgReadIndex"))
            body = rows[2,"step","MsgReadIndex"][0][1]
            assert body[3]=="true"
            g["lock"].append(int(body[4]))
            g["step"].append(int(body[5]))
            g["ready"].append(int(body[6]))
        else:
            accepted = start
            returned = state
        if hb:
            g["startHB"].append(hb[0]-accepted)
            c["beforeStep"] += hb[0]<accepted
            c["noHBbefore"] += hb[0] > returned
        if ack and i!=2 and len(hb)==len(ack)==2:
            assert ack[0]<ack[1]
            _, first = min(rows[2,"step","MsgHeartbeatResponse"])
            peer, = [j for j in (0,1) if nodes[j]==first[1]]
            if all(len(rows[s,e,k])==1 for s,e,k in
                   [(peer,"step","MsgHeartbeat"),(peer,"send_started","MsgHeartbeatResponse")]):
                t,r = rows[peer,"step","MsgHeartbeat"][0]
                u,v = rows[peer,"send_started","MsgHeartbeatResponse"][0]
                h, = [x for x,f in rows[2,"send_started","MsgHeartbeat"] if f[2]==nodes[peer]]
                assert r[1:4]==[nodes[2],nodes[peer],"true"] and v[1:3]==[nodes[peer],nodes[2]]
                assert first[1:4]==[nodes[peer],nodes[2],"true"]
                costs = sum(map(int,first[4:7]+r[4:7]))
                c["paired"]+=1
                g["paired_round"].append(ack[0]-h)
                g["paired_release"].append(u-t)
                g["paired_processing"].append(costs)
                g["paired_remainder"].append(ack[0]-h-(u-t)-costs)
                c["negative_release"] += u<t
                c["negative_pair"] += g["paired_remainder"][-1]<0
        if ack:
            c["beforeACK"] += ack[0] > returned
            if hb:
                g["firstHBtoACK"].append(ack[0]-hb[0])
                g["firstHBtoMin"].append(min(ack[0],returned)-hb[0])
                g["afterMin"].append(max(0,returned-ack[0]))
    for i, values in sorted(groups.items()):
        print(b,i,{k:round(mean(z)/1000,3) for k,z in values.items()}, dict(counts[i]))
assert all(offset[i] == len(raw[i]) for i in raw)
```

### Сохранённый вывод

```text
0 0 {'W': 560.806, 'inbound_total_MsgReadIndex': 10.057, 'inbound_total_MsgReadIndexResp': 16.176, 'A': 8.97, 'B': 275.475, 'R': 276.361, 'lock': 0.333, 'step': 4.166, 'ready': 5.558, 'startHB': 26.292, 'paired_round': 210.876, 'paired_release': 25.698, 'paired_processing': 15.357, 'paired_remainder': 169.821, 'firstHBtoACK': 226.145, 'firstHBtoMin': 224.872, 'afterMin': 24.311} {'HB counts 2': 1358, 'ACK counts 2': 1358, 'negative R': 0, 'cancel': 2, 'beforeStep': 0, 'noHBbefore': 0, 'paired': 1358, 'negative_release': 0, 'negative_pair': 0, 'beforeACK': 11, 'HB counts 4': 7, 'ACK counts 4': 7}
0 1 {'W': 563.849, 'inbound_total_MsgReadIndex': 10.062, 'inbound_total_MsgReadIndexResp': 16.012, 'A': 8.488, 'B': 273.196, 'R': 282.166, 'lock': 0.449, 'step': 4.119, 'ready': 5.494, 'startHB': 25.944, 'firstHBtoACK': 223.444, 'firstHBtoMin': 222.77, 'afterMin': 24.482, 'paired_round': 208.457, 'paired_release': 25.328, 'paired_processing': 14.726, 'paired_remainder': 168.403} {'HB counts 4': 5, 'ACK counts 4': 5, 'negative R': 0, 'cancel': 0, 'beforeStep': 0, 'noHBbefore': 0, 'beforeACK': 7, 'HB counts 2': 1343, 'ACK counts 2': 1343, 'paired': 1343, 'negative_release': 0, 'negative_pair': 0}
0 2 {'W': 261.43, 'startHB': 13.785, 'firstHBtoACK': 260.251, 'firstHBtoMin': 247.645, 'afterMin': 0.0} {'HB counts 2': 1338, 'ACK counts 2': 1259, 'beforeStep': 0, 'noHBbefore': 0, 'beforeACK': 1346, 'ACK counts 1': 79, 'HB counts 4': 8, 'ACK counts 4': 8}
3 0 {'W': 765.565, 'inbound_total_MsgReadIndex': 11.827, 'inbound_total_MsgReadIndexResp': 19.954, 'A': 11.595, 'B': 371.819, 'R': 382.15, 'lock': 0.992, 'step': 4.804, 'ready': 6.032, 'startHB': 30.83, 'paired_round': 292.181, 'paired_release': 30.248, 'paired_processing': 17.535, 'paired_remainder': 244.398, 'firstHBtoACK': 313.762, 'firstHBtoMin': 309.476, 'afterMin': 31.513} {'HB counts 2': 1358, 'ACK counts 2': 1358, 'negative R': 0, 'cancel': 0, 'beforeStep': 0, 'noHBbefore': 0, 'paired': 1358, 'negative_release': 0, 'negative_pair': 0, 'beforeACK': 38, 'HB counts 4': 7, 'ACK counts 4': 7}
3 1 {'W': 766.329, 'inbound_total_MsgReadIndex': 12.079, 'inbound_total_MsgReadIndexResp': 18.721, 'A': 11.796, 'B': 375.037, 'R': 379.496, 'lock': 1.28, 'step': 4.861, 'ready': 5.938, 'startHB': 31.028, 'paired_round': 303.425, 'paired_release': 30.05, 'paired_processing': 17.576, 'paired_remainder': 255.8, 'firstHBtoACK': 323.203, 'firstHBtoMin': 315.838, 'afterMin': 28.172} {'HB counts 2': 1342, 'ACK counts 2': 1342, 'negative R': 0, 'cancel': 3, 'beforeStep': 0, 'noHBbefore': 0, 'paired': 1342, 'negative_release': 0, 'negative_pair': 0, 'beforeACK': 46, 'HB counts 4': 6, 'ACK counts 4': 6}
3 2 {'W': 356.932, 'startHB': 14.806, 'firstHBtoACK': 359.291, 'firstHBtoMin': 342.039, 'afterMin': 0.0} {'HB counts 2': 1335, 'ACK counts 2': 1261, 'beforeStep': 0, 'noHBbefore': 0, 'beforeACK': 1345, 'HB counts 4': 11, 'ACK counts 4': 11, 'ACK counts 1': 73, 'ACK counts 0': 1}
5 0 {'W': 533.713, 'inbound_total_MsgReadIndex': 9.715, 'inbound_total_MsgReadIndexResp': 13.23, 'A': 7.991, 'B': 273.073, 'R': 252.649, 'lock': 0.208, 'step': 4.179, 'ready': 5.329, 'startHB': 26.017, 'paired_round': 207.046, 'paired_release': 24.187, 'paired_processing': 14.885, 'paired_remainder': 167.973, 'firstHBtoACK': 223.21, 'firstHBtoMin': 222.366, 'afterMin': 24.69} {'HB counts 2': 1355, 'ACK counts 2': 1355, 'negative R': 0, 'cancel': 0, 'beforeStep': 0, 'noHBbefore': 0, 'paired': 1355, 'negative_release': 0, 'negative_pair': 0, 'beforeACK': 8, 'HB counts 4': 10, 'ACK counts 4': 10}
5 1 {'W': 529.491, 'inbound_total_MsgReadIndex': 9.548, 'inbound_total_MsgReadIndexResp': 12.755, 'A': 7.641, 'B': 271.278, 'R': 250.572, 'lock': 0.297, 'step': 4.067, 'ready': 5.184, 'startHB': 25.694, 'paired_round': 208.534, 'paired_release': 23.76, 'paired_processing': 14.768, 'paired_remainder': 170.006, 'firstHBtoACK': 221.763, 'firstHBtoMin': 220.931, 'afterMin': 24.654} {'HB counts 2': 1343, 'ACK counts 2': 1343, 'negative R': 0, 'cancel': 0, 'beforeStep': 0, 'noHBbefore': 0, 'paired': 1343, 'negative_release': 0, 'negative_pair': 0, 'beforeACK': 8, 'HB counts 4': 5, 'ACK counts 4': 5}
5 2 {'W': 251.932, 'startHB': 12.124, 'firstHBtoACK': 249.554, 'firstHBtoMin': 239.808, 'afterMin': 0.0} {'HB counts 2': 1337, 'ACK counts 2': 1294, 'beforeStep': 0, 'noHBbefore': 0, 'beforeACK': 1346, 'ACK counts 1': 43, 'HB counts 4': 9, 'ACK counts 4': 9}
6 0 {'W': 1804.581, 'inbound_total_MsgReadIndex': 27.608, 'inbound_total_MsgReadIndexResp': 31.12, 'A': 27.471, 'B': 876.526, 'R': 900.584, 'lock': 10.092, 'step': 7.889, 'ready': 9.627, 'startHB': 53.219, 'paired_round': 714.46, 'paired_release': 47.463, 'paired_processing': 32.992, 'paired_remainder': 634.004, 'firstHBtoACK': 782.474, 'firstHBtoMin': 754.896, 'afterMin': 68.41} {'HB counts 2': 1353, 'ACK counts 2': 1353, 'negative R': 0, 'cancel': 4, 'beforeStep': 0, 'noHBbefore': 0, 'paired': 1353, 'negative_release': 0, 'negative_pair': 0, 'beforeACK': 86, 'HB counts 4': 12, 'ACK counts 4': 12}
6 1 {'W': 1793.068, 'inbound_total_MsgReadIndex': 26.816, 'inbound_total_MsgReadIndexResp': 30.901, 'A': 24.972, 'B': 847.673, 'R': 920.423, 'lock': 7.495, 'step': 8.738, 'ready': 10.583, 'startHB': 58.528, 'paired_round': 730.927, 'paired_release': 46.252, 'paired_processing': 29.875, 'paired_remainder': 654.8, 'firstHBtoACK': 779.083, 'firstHBtoMin': 741.275, 'afterMin': 47.87} {'HB counts 2': 1341, 'ACK counts 2': 1341, 'negative R': 0, 'cancel': 6, 'beforeStep': 0, 'noHBbefore': 0, 'paired': 1341, 'negative_release': 0, 'negative_pair': 0, 'beforeACK': 149, 'HB counts 4': 7, 'ACK counts 4': 7}
6 2 {'W': 1035.125, 'startHB': 25.383, 'firstHBtoACK': 1070.29, 'firstHBtoMin': 1006.446, 'afterMin': 0.0} {'HB counts 2': 1320, 'ACK counts 2': 1133, 'beforeStep': 0, 'noHBbefore': 0, 'beforeACK': 1344, 'ACK counts 1': 186, 'HB counts 4': 25, 'ACK counts 4': 24, 'ACK counts 0': 2, 'HB counts 3': 1, 'ACK counts 3': 1}
```
