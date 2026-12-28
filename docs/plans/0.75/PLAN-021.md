# PLAN-021 · Новые операции карты

**28.12.2026 · Принят Claude к исполнению, автор — второй архитектор Codex. Раздел 17 с правками после ревью имеет приоритет.** Исходники сверены статически в рабочем дереве на базе `24832bc80ec61ccd5fe9f4a931d9872f5c2464f1`. Сборок и прогонов при подготовке плана не было. Результаты новых тестов ниже ожидаемые. Этапы A–F пока не приняты.

[Выпуск 0.75](../V0_75_EXTENDED_IMAP_SURFACE_PLAN.md) · [Реестр](../V0_75_RELEASE_READINESS.md#plan-versions) · [PLAN-020](PLAN-020.md) · [Правила](../../RULES.md) · [Совместимость](../../COMPAT.md) · [ADR-0024](../../adr/0024-imap-quorum-backed-read-barrier.md) · [ADR-0025](../../adr/0025-imap-cluster-time-authority.md)

## 1. Цель и границы

Работать только в `C:\Workspace\prj\jq\cashe\hydracache-075-od7`, ветка `docs/0.75-od7-latency-budget`. Перед началом сверить фактический HEAD и изменения поверх него. В момент подготовки плана идут правки PLAN-020. Его незавершённые тесты `imap_put_confirmation*` в основание этого решения не входят.

Основание — решение владельца от 28.12.2026 реализовать новые операции карты, управление TTL, HC/2, Rust и Java SDK, Java-фасад и фильтры подписок. Наследуем R-1–R-8, R-10, R-11. [Оценка Claude](../../testing/imap/0.75/od7-local-plan021/claude-evaluation.md) уточняет [ответ первого архитектора](../../testing/imap/0.75/od7-local-plan021/architect-1.md) и [первоначальное предложение](../../testing/imap/0.75/od7-local-plan021/claude-proposal.md).

**Результат.** Клиент одним вызовом получает авторитетный исход операции над одним ключом. Условие, истечение, прежние байты, новая версия, срок, учёт ресурсов и вид события определяются одним серверным решением. Повтор с подтверждённой идентичностью возвращает первоначальный исход. Потеря ответа без такой возможности остаётся неопределённостью.

| Входит | Требуемый результат |
|---|---|
| `containsKey` | Проверка присутствия без передачи значения клиенту |
| `putIfAbsent` | Единственный победитель при конкуренции, остальные получают живое прежнее значение |
| `getAndPut` | Атомарный обмен с возвратом прежнего значения |
| `getAndRemove`, `remove(key)` | Атомарное удаление с возвратом прежнего значения |
| `replace(key, value)` | Замена только существующей записи с возвратом прежнего значения |
| `replace(key, expected, replacement, ttl)` | Сравнение точных байтов и атомарная замена с явной политикой TTL |
| `setTtl`, `remainingTtl` | Изменение срока без изменения байтов и чтение трёх состояний срока |
| Подписки | Карта, точный ключ, виды событий, ограниченная доставка текущего значения, видимый разрыв и восстановление |
| Протоколы и SDK | HC/1 v5 как версионированное представление, HC/2 поколения 7, полные Rust и Java SDK, `HydraMap`, совместимость Python |
| Распределённый путь | Реализация и испытания сразу, возможность выключена в рабочем профиле |

**Это по-прежнему не распределённые транзакции.** Нет общей атомарности нескольких ключей, межрегиональной линеаризуемости, удалённого исполнения кода, предикатов и серверных пользовательских функций.

### 1.1. Что сохраняем

- Старые `get`, `put`, `delete`, CAS с нулевым TTL, условное удаление, Batch, блокировки, сессии и подписки. Единственное обязательное исправление старой семантики в A — отказ вместо молчаливой потери ненулевого TTL у CAS.
- `HydraMap.put(K,V)` и `put(K,V,Duration)` остаются `void`. Старые Java-дескрипторы, варианты результатов Rust и номера сообщений сохраняются.
- Единственный владелец данных для каждого профиля. Локальный `LocalClientDataBackend` и распределённый `RoutedValueBackend` используют общее решение. Новая самостоятельная карта, отдельный журнал результатов и клиентская последовательность GET → PUT запрещены.
- ADR-0024, ReadIndex, проверка назначений и префикса, обязательные синхронные ACK, существующие бюджеты времени и памяти, ограниченная история и правила восстановления.
- Действующий экспериментальный профиль chrony и его проверки конечного TTL у PUT. Разрешение нового конечного TTL в рабочем распределённом профиле ждёт OD-2.
- Подтверждение после смены эпохи из PLAN-020 остаётся только у предусмотренного им анонимного одиночного PUT без TTL. Новые операции не получают этот путь.
- Статусы `provisional`, `production_enabled=false` и открытые ворота выпуска. План не меняет порядок релизов в [releases.toml](../releases.toml).

### 1.2. Что отложено

| Работа | Причина и следующий рубеж |
|---|---|
| Новые пакетные варианты, подробные квитанции и общий пересмотр Batch | Отдельный W3. Здесь исправляем старый пакетный CAS и сохраняем существующие варианты |
| `size`, `clear`, `destroy`, обходы, курсоры, коллекционные операции | Отдельные семантика, ограничения и решение OD-6 |
| Max-idle | OD-9. Не принимать как TTL |
| Новые команды RESP, включение HC/1 рядом с распределённым HC/2 | Нужен отдельный W10j с доказательством общей карты. Текущий `config.rs:724–751` запрещает такое сочетание |
| Новые публичные методы Python | Решение владельца ограничивает расширение SDK языками Rust и Java. Python сохраняет прежнюю поверхность и совместимость |
| Сессии с последовательными номерами из [K7](../../testing/imap/0.75/release-prior-art.md#k7) | Нужны самостоятельные правила выдачи, восстановления и необратимого закрытия сессий |
| Расширение PLAN-020 на новые операции | Отдельное решение после живого M3. Совпадение содержимого двух запросов не доказывает тождество вызовов |
| Сборка мусора распределённых tombstone | Нет полного доказательства безопасного префикса всех обязательных копий и целей переноса |
| Включение распределённой возможности | После принятого каркаса D5 и OD-7. Конечный TTL дополнительно ждёт OD-2 |
| Заявление о полной совместимости с Hazelcast, производительности и готовности выпуска | Отдельные W10i, W11 и W12 |

Решение владельца изменило объём разработки. Оно не отменило [условие D5](../V0_75_EXTENDED_IMAP_SURFACE_PLAN.md#L3048-L3053), [условие OD-2](../V0_75_EXTENDED_IMAP_SURFACE_PLAN.md#L1261-L1278) и [порядок приёмки](../V0_75_RELEASE_READINESS.md#L291).

### 1.3. Обозначения

Далее пути к исходникам относительно корня рабочего дерева.

| Сокращение | Каталог |
|---|---|
| `C/` | `crates/hydracache/src/` |
| `P/` | `crates/hydracache-client-protocol/src/` |
| `X/` | `crates/hydracache-client-transport-axum/src/` |
| `H/` | `crates/hydracache-client-hc2/` |
| `I/` | `crates/hydracache-client-plane-spike/` |
| `S/` | `crates/hydracache-server/src/` |
| `T/` | `crates/hydracache-server/tests/` |
| `M/` | `crates/hydracache-cluster-testkit/src/` |
| `Z/` | `crates/xtask/src/` |
| `J/` | `sdks/java/hydracache-client-hc2/src/main/java/io/hydracache/client/hc2/` |
| `F/` | `sdks/java/hydracache-hazelcast-facade/src/main/java/io/hydracache/hazelcast/` |
| `D/` | `docs/testing/imap/0.75/` |
| `V` | `docs/plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md` |

Здесь и далее номера строк относятся к прочитанному рабочему дереву. После завершения PLAN-020 искать по функциям. Все новые имена типов, полей, функций и тестов ниже являются предлагаемыми назначениями PLAN-021.

## 2. Сверка исходного состояния

### 2.1. Подтверждённые факты

| Место | Что происходит сейчас |
|---|---|
| `H/proto/hc2_contract.proto:83–153` | Пять одиночных операций карты и один Batch. У CAS есть `ttl_ms = 4`. У `MutationResult` только `applied` |
| `H/src/client.rs:366–391`, `J/internal/GrpcHydraCacheClient.java:259–267` | Оба SDK передают TTL старого CAS в миллисекундах |
| `S/hc2.rs:1083–1130,1247–1256,1293–1320` | Распределённый CAS допускает только нулевой TTL. Локальный теряет поле при `to_client_request`. Локальный Batch выполняется поэлементно |
| `S/hc2_bulk.rs::normalize` | Распределённый пакет сначала нормализуется целиком. Ненулевой TTL у CAS уже вызывает `Unsupported` |
| `P/lib.rs:720–726`, `X/local_backend.rs::handle_compare_and_set` | В `ClientRequest::CompareAndSet` нет TTL. Обе локальные ветки успеха записывают `StoredValue::persistent` |
| `S/imap_value_decision.rs::WriteOp::decide` | CAS очищает срок. Есть `PutIf`, `Cas`, `RemoveIf`, `Expire`, `Persist`, `Extend`, `ExpireDue`. Нет требуемого общего результата |
| `S/hc2.rs:661–685` | Локальный сервер возвращает все запрошенные номера возможностей. В member-профиле список ограничен `Data`, `Batch`, `Subscriptions` |
| `X/lib.rs:412–418`, `X/local_backend.rs:541–633` | Локальный ключ повторов состоит из арендатора и ID. Для PUT сохраняется только время истечения. Повтор возвращает `Stored` без сравнения запроса |
| `X/lib.rs:450–453` | `StoredValue` хранит байты и срок. Версии записи нет |
| `S/imap_value_journal.rs:77–108,409–429,448–468` | `CachedDecision` уже содержит digest запроса и `ClientResponse`. Поддерживаются материализованный и подтверждённый pending-исходы |
| `S/imap_value_plane.rs:2244–2353` | Повтор проверяется до нового решения. Неуспешное условие с ID может породить `outcome_only`. В сравнении pending допускается `None == None` |
| `S/imap_value_snapshot.rs::admit_snapshot_growth` | До применения проверяется прогноз размера метаданных и полного образа |
| `S/imap_value_view.rs::response_bytes`, `charge` | Учитываются прежние варианты ответа, в том числе `CasMismatch.current`, и pending. Новый вариант придётся добавить явно |
| `S/hc2.rs:738–800,837–858,1458–1525` | Локальные события выводятся из входного запроса и доставляются подпискам этого соединения. Параметр `include_value` локально не сохраняется |
| `X/edge_state.rs:465–500`, `X/lib.rs:100–165` | Есть ограниченная общая шина с проверкой арендатора. Сейчас она передаёт только метаданные |
| `S/imap_value_journal.rs:35–72,705–735` | Распределённая история хранит 16 версий. Архив содержит ключ и digest значения, без доказанного вида изменения |
| `S/value_plane_subscription.rs::ClusterSubscriptionCoordinator::run` | Учитывается `through` страницы, в том числе без совпавших событий. При смене эпохи и потере истории формируется gap |
| `F/HydraMap.java:57–67` | Трёхаргументный `replace` делегирует четырёхаргументному с `Duration.ZERO`. Четырёхаргументный всегда вызывает старый CAS |
| `H/src/reconnect.rs:419–496`, `J/RecoveringHydraCacheClient.java:131–163,630–637` | Для существующих мутаций наличие непустого ID участвует в разрешении автоматического повтора. Для новых операций этого недостаточно |

### 2.2. Ошибка первого архитектора

**Нельзя реализовать новые чтения простой проекцией существующего `lookup_ttl`.** В первом заключении повторное использование `lookup_ttl` предложено без необходимого изменения его результата.

`S/imap_value_plane.rs:916–956` возвращает `TtlState::Missing`, `Persistent` или `ExpiresIn`. `JournalReadLane::read_live` при `upper >= deadline` возвращает `unavailable`, включая случай, когда нижняя граница уже достигла срока, а tombstone ещё не подтверждён. Метод не сообщает `expired_before_operation`, версию прежней записи и причину отсутствия.

В локальном пути есть дополнительная потеря информации. `X/local_backend.rs:990–998` запускает sweep до разбора операции. `live_value` и `live_entry_mut` могут физически удалить запись при проверке. После такого удаления восстановить факт истечения из одного `None` невозможно.

Поэтому повторно используем **барьер и проверку полномочий** `read_at_proven`. Добавляем отдельную проекцию метаданных и различаем доказанное истечение, обычное отсутствие и отказ часов. До подтверждения необходимого tombstone сохраняем действующее ограждение распределённых чтений.

Ещё четыре уточнения для исполнителя.

1. Добавление варианта `ClientResponse` само по себе не меняет digest старых сертификатов. `Mutation::certificate` хеширует конкретное сериализованное значение. Требуется доказать неизменность старых сериализаций и зарегистрировать новые формы.
2. Обходить `pending_retry` для анонимных новых операций недостаточно. `ValueJournal::install_with_batch:767–781` допускает равный существующему pending объект. Решение об отказе должно приниматься до построения второго равного изменения.
3. В старом HC/2 уже есть отдельное ограничение очереди ответов в 1 МиБ. `OutboundQueue::reserve` ограничивает списание через `clamp`. Это не предел размера ответа. Серверный gRPC допускает 8 МиБ, клиентские настройки Rust и Java по умолчанию допускают 4 МиБ.
4. Простая модель `M/value_plane_model_075.rs::apply_operation` использует `saturating_add` и допускает `Preserve` со значением `previous_expiry=None`. Для проверки вставки с `Preserve` и переполнения использовать также `M/value_plane_service_075.rs::expiry` и самостоятельную таблицу ожидаемых результатов.

### 2.3. Что пока не доказано

Не доказаны стоимость увеличенного исхода, предельный размер внутреннего сообщения с двумя значениями, отсутствие регрессии старого пути после выделения общей функции, производственная пригодность часов, полнота восстановления слушателей и выполнение бюджета OD-7.

В частности, успешная проверка `admit_snapshot_growth` не доказывает, что изменение поместится в сетевой конверт репликации. Проверять оба ограничения раздельно.

## 3. Как это решено у других

[Обзор и исходные ревизии](../../testing/imap/0.75/release-prior-art.md#sources), [повторы и образцы протокола](../../testing/imap/0.75/release-prior-art.md#L3053-L3070). Ниже только места, прочитанные непосредственно в исходниках соседних проектов. Пути в таблице начинаются от корня соответствующего проекта. Реализация HydraCache самостоятельная.

| Проект и место | Берём | Не берём |
|---|---|---|
| Hazelcast `880efabcd8`, `hazelcast/src/main/java/com/hazelcast/map/impl/recordstore/DefaultRecordStore.java::putInternal`, строки 999–1058 | Одну проверку записи с учётом срока, ранний выход при невыполненном условии, выбор между вставкой и обновлением | Загрузку из внешнего хранилища, перехватчики, произвольную комбинацию параметров на проводе |
| Hazelcast, тот же файл, `replace`, строки 1230–1241, и `recordstore/expiry/ExpirySystemImpl.java::add`, строки 162–175 | Явное решение о сроке при успешной замене | Семантику `UNSET` и пересчёт срока из конфигурации карты |
| Hazelcast, `hazelcast/src/test/java/com/hazelcast/map/ExpirationTimeTest.java::put_without_ttl_after_put_with_ttl_cancels_previous_ttl`, `replace_shifts_expiration_time_when_succeeded`, `replace_does_not_shift_expiration_time_when_failed` | Раздельные проверки обычной записи, успешного и неуспешного replace | Сдвиг абсолютного срока у нашего `Preserve` |
| Hazelcast, `hazelcast/src/main/java/com/hazelcast/map/impl/operation/PutIfAbsentOperation.java::applyState`, `afterRunInternal`, `shouldBackup` | Изменение записи и обычное событие только для победителя | Отказ от сохранения доказанного отрицательного исхода с ID |
| Hazelcast, `hazelcast/src/main/java/com/hazelcast/map/impl/EntryEventFilter.java::eval`, строки 53–54 | Фильтрацию точного ключа на сервере | Java object equality для произвольных пользовательских типов |
| Redis `57a00274b`, `src/t_string.c::setGenericCommand`, строки 87–145, `parseExtendedStringArgumentsOrReply`, строки 301–350 | Совместное решение об условии, прежних байтах и сроке, проверку несовместимых параметров | Перегруженный синтаксис SET. `PERSIST` в этом разборе относится к GETEX, для SET предусмотрен `KEEPTTL` |
| Olric `792bb41fc`, `internal/dmap/atomic.go::getPut`, строки 112–137, `internal/dmap/put.go::checkPutConditions`, строки 257–289 | Одну область исключения для чтения и записи, проверку истечения до NX | Склейку имени карты с ключом без длины, самостоятельные сетевые GET и PUT |
| TiKV `bf73df27b`, `src/storage/txn/commands/compare_and_swap.rs::RawCompareAndSwap::process_write`, строки 71–147 | Сравнение и получение предыдущих байтов в одном решении, отдельный исход несовпадения | Собственную модель транзакций и форматы журналов TiKV |
| ScyllaDB `cd79b9911`, `mutation/atomic_cell.hh::is_live`, `has_expired`, строки 218–225, 262–263 | Проверку tombstone и границу истечения `expiry <= now` | Сравнение необработанных часов разных участников как источник полномочий |

**Существенное различие с Hazelcast.** В HydraCache новый `replace(key,value)` без явного TTL сохраняет прежний абсолютный срок. Повторные замены не отодвигают истечение. `getAndPut` без TTL устанавливает `Eternal`. Указывать это в JavaDoc и в таблице расхождений.

## 4. Контракт, который фиксируем до генерации

Сверять с [операциями](../../testing/imap/0.75/operation-contract.json), [матрицей интерфейсов](../../testing/imap/0.75/surface-equivalence.json), [повторами](../../testing/imap/0.75/retry-idempotency.json), [стадиями мутации](../../testing/imap/0.75/mutation-stages.json), [пределами](../../testing/imap/0.75/resource-bounds.json) и [реестром методов](../../integrations/imap-compatibility-0.75.md).

### 4.1. Общее решение

Ввести закрытый набор операций с заимствованными байтами в `C/grid/map_mutation.rs`. Подключить через `C/grid/mod.rs` и `C/lib.rs`. Модуль не зависит от HTTP, protobuf, Java, sled и Raft. В обоих backend использовать существующие типы записи и способов установки.

```rust
pub enum MapTtl {
    Preserve,
    Eternal,
    ExpireAfter(Duration),
}

pub enum MapMutation<'a> {
    PutIfAbsent { value: &'a [u8], ttl: MapTtl },
    GetAndPut { value: &'a [u8], ttl: MapTtl },
    GetAndRemove,
    ReplaceIfPresent { value: &'a [u8], ttl: MapTtl },
    ReplaceIfValue {
        expected: &'a [u8],
        value: &'a [u8],
        ttl: MapTtl,
    },
    SetTtl { ttl: MapTtl },
}

pub enum MapTransition {
    Inserted,
    Replaced,
    Removed,
    Present,
    Absent,
    Mismatch,
}

pub enum RemainingTtl {
    Absent,
    Eternal,
    ExpiresIn(Duration),
}

pub enum MapChange<'a> {
    Unchanged,
    Store { value: &'a [u8], expires_at_ms: Option<u64> },
    Tombstone,
}
```

Для старых операций использовать внутренние адаптеры с прежней проекцией ответа. В частности, старый безусловный DELETE сохраняет действующую семантику записи tombstone. Не превращать публичный `MapMutation` в перечисление всех команд Redis и блокировок.

```rust
pub struct MapMutationOutcome<'a> {
    pub transition: MapTransition,
    pub applied: bool,
    pub expired_before_operation: bool,
    pub previous: Option<&'a [u8]>,
    pub entry_version: Option<u64>,
    pub ttl: RemainingTtl,
    pub change: MapChange<'a>,
    pub entry_delta: i8,
    pub value_bytes_delta: i64,
    pub event: Option<MapEventKind>,
}
```

Вход `decide_map_mutation` — состояние записи, операция, допустимое наблюдение времени и предлагаемая следующая версия. Состояние содержит байты, прежнюю версию, абсолютный срок и признак tombstone. На выходе нет сетевых ACK, записи в журнал или отправки сообщения.

`previous` заимствован до завершения проверок размеров. В собственные байты копировать только требуемое значение и только после допуска. Для изменения исключительно TTL повторно использовать прежние байты.

### 4.2. Время и истечение

`ExpireAfter` принимает ровно положительное целое число миллисекунд. Существующая верхняя граница обоих SDK — 3650 суток, то есть `315360000000` мс. Принять её для новых методов на всех интерфейсах.

- Ноль, отрицательная длительность, дробная миллисекунда, переполнение преобразования и превышение верхней границы дают `invalid_argument`.
- Не преобразовывать положительные наносекунды в ноль. Существующие `ttl_millis` и `ttlMillis` округляют вниз, поэтому для новых методов нужна отдельная строгая проверка.
- `Eternal` очищает срок. `Preserve` переносит прежний абсолютный deadline без пересчёта.
- `Preserve` при попытке вставить отсутствующую запись даёт `invalid_argument`. `putIfAbsent` вообще не принимает `Preserve`.
- У `replace` сначала проверяется условие присутствия или совпадения. Отсутствие даёт отрицательный исход `absent`. Срок отсутствующей записи не вычисляется.
- У `setTtl` допустимы только `Eternal` и `ExpireAfter`. Применение к отсутствующей записи даёт явный отрицательный исход `absent`.
- Прежние `put(..., Duration.ZERO)` и CAS с нулевым TTL остаются совместимыми.

В локальном backend использовать существующее время с монотонным нижним пределом `LocalBackendExecution::now_ms`. Для новой операции получить наблюдение под защитой записи.

В распределённом backend использовать полученные у владельца границы `[lower, upper]`.

| Условие | Решение |
|---|---|
| Нет срока | Запись жива независимо от наличия часов TTL |
| `upper < deadline` | Запись жива, гарантированный остаток `deadline - upper` |
| `lower < deadline <= upper` | Явный отказ из-за неопределённости времени |
| `lower >= deadline` | Запись истекла. Мутация использует существующие правила W10d. Чтение соблюдает ограждение до подтверждения tombstone |
| Нужны часы, допустимого наблюдения нет | `not_ready`, без изменения данных |
| `ExpireAfter(ms)` | `upper.checked_add(ms)`, единственное вычисление у владельца |
| Переполнение времени или версии | Явный отказ до установки |

`expired_before_operation` — независимый признак, установленный только при доказанном истечении рассматриваемой записи. Он не заменяет `inserted`, `replaced` или `absent`. Если предыдущая очистка уже уничтожила сведения о причине отсутствия, сообщать `absent` без выдуманного признака.

Сохранённый исход содержит первоначальный TTL на момент решения и первоначальную версию. Повтор не пересчитывает оставшийся срок. Текущее состояние после повтора запрашивается отдельно через `remainingTtl`.

### 4.3. Таблица переходов

Обозначения — `V` прежние живые байты, `N` новое значение, `D` прежний абсолютный срок, `T` выбранная директива. `—` означает отсутствие возвращаемого значения. Пустое значение `[]` является присутствующим значением.

| Операция | До | Переход | `applied` | `previous` | После | Событие |
|---|---|---|---|---|---|---|
| `containsKey` | Нет | `absent` | Чтение | — | Нет | — |
| `containsKey` | `V,D` | `present` | Чтение | — | `V,D` | — |
| `remainingTtl` | Нет | `absent` | Чтение | — | `Absent` | — |
| `remainingTtl` | `V,∞` | `present` | Чтение | — | `Eternal` | — |
| `remainingTtl` | `V,D` | `present` | Чтение | — | `ExpiresIn` | — |
| `putIfAbsent` | Нет | `inserted` | Да | — | `N,T` | `Added` |
| `putIfAbsent` | `V,D` | `present` | Нет | `V` | `V,D` | — |
| `getAndPut` | Нет, `T ≠ Preserve` | `inserted` | Да | — | `N,T` | `Added` |
| `getAndPut` | Нет, `Preserve` | `invalid_argument` | Нет | — | Нет | — |
| `getAndPut` | `V,D` | `replaced` | Да | `V` | `N,T` | `Updated` |
| `getAndRemove` | Нет | `absent` | Нет | — | Нет | — |
| `getAndRemove` | `V,D` | `removed` | Да | `V` | Tombstone или удаление | `Removed` |
| `replace(key,value)` | Нет | `absent` | Нет | — | Нет | — |
| `replace(key,value)` | `V,D` | `replaced` | Да | `V` | `N,T` | `Updated` |
| `replace(key,expected,value,ttl)` | Нет | `absent` | Нет | — | Нет | — |
| То же | `V ≠ expected` | `mismatch` | Нет | — | `V,D` | — |
| То же | `V = expected` | `replaced` | Да | — | `N,T` | `Updated` |
| `setTtl` | Нет | `absent` | Нет | — | Нет | — |
| `setTtl` | `V,D` | `replaced` | Да | — | `V,T` | `Updated` |
| Старый условный remove | Нет или несовпадение | Прежний отрицательный ответ | Нет | По старому контракту | Без изменения | — |
| Старый условный remove | Совпадение | Прежний положительный ответ | Да | По старому контракту | Tombstone или удаление | `Removed` |
| Подтверждённое истечение | Действительная версия и срок | Удаление по сроку | Да | — | Tombstone или удаление | `Expired` |
| Просроченный таймер | Уже другая версия или срок | Без изменения | Нет | — | Без изменения | — |
| Повтор сохранённого исхода | Любое | Первоначальный результат | Первоначальный | Первоначальное | Без изменения | — |

При истёкшей записи применять строку отсутствия с `expired_before_operation=true`, если истечение доказано этой операцией. Само обнаружение просрочки не создаёт второе событие удаления. Отдельно установленный tombstone истечения имеет собственное событие. Вставка вместо просроченного значения даёт `Added`. Проверить обе законные последовательности с активным таймером.

Успешная запись тех же байтов и успешный `setTtl` с тем же результатом срока остаются успешными мутациями. Это соответствует `M/value_plane_service_075.rs:1592–1638`. Не переносить сюда поведение прежнего `Persist`, который при уже вечной записи может вернуть `applied=false`.

**Версии.** Для изменения возвращать версию новой записи или tombstone. При `present` и `mismatch` возвращать версию наблюдавшейся живой записи. При отсутствии допустимо отсутствие версии. Для диагностики отдельно передавать подтверждённую версию партиции. `outcome_only` может продвинуть префикс партиции, сохранив прежнюю версию записи и не создав события.

### 4.4. Значения TTL по умолчанию

| Метод | По умолчанию | Явные варианты |
|---|---|---|
| `putIfAbsent` | `Eternal` | `Eternal`, `ExpireAfter` |
| `getAndPut` | `Eternal` | `Preserve`, `Eternal`, `ExpireAfter` |
| `replace(key,value)` | `Preserve` | `Preserve`, `Eternal`, `ExpireAfter` |
| Новый условный replace с директивой | Директива обязательна | `Preserve`, `Eternal`, `ExpireAfter` |
| Старый `replace(key,expected,value)` | Прежнее очищение TTL | Старый CAS с нулём |
| Старый `replace(key,expected,value,Duration.ZERO)` | Прежнее очищение TTL | Старый CAS с нулём |
| `setTtl` | Директива обязательна | `Eternal`, `ExpireAfter` |
| `getAndRemove`, чтения | Не применяется | Передача TTL запрещена |

Для любого отказа условия, переполнения, нарушения квоты и неверного запроса не менять прежние живые байты и срок.

### 4.5. HC/2 поколения 7

Авторитетный файл — [hc2_contract.proto](../../../crates/hydracache-client-hc2/proto/hc2_contract.proto). Сохранить пакет `hydracache.client.v2alpha`, Java package и `ClientPlaneAlpha.Open`.

**Одна смена поколения.** Допустимые поколения `5`, `6`, `7`. Новые операции требуют ровно согласованного поколения 7 и конкретной принятой возможности. Старое подтверждение произвольного capability не является доказательством поддержки.

Свободные номера сверены по текущему файлу. Не занимать `Capability 7..15`, `StableErrorCode 13..31`, `RetryDirective 5..15`, `InvocationRequest 111..119`, `InvocationResponse 106..119`, `BatchItem 105..119`, `ClientEnvelope 24..31`, `ServerEnvelope 25..31`. Сохранить все ранее зарезервированные имена.

Оставить `Capability 16` и `RequestMeta 16..18` свободными для отдельного решения K7. Поля сессий здесь не добавлять.

**Дополнения к существующим перечислениям и сообщениям**

```proto
// enum Capability
CAPABILITY_MAP_PUT_IF_ABSENT = 17;
CAPABILITY_MAP_GET_AND_PUT = 18;
CAPABILITY_MAP_GET_AND_REMOVE = 19;
CAPABILITY_MAP_REPLACE_IF_PRESENT = 20;
CAPABILITY_MAP_REPLACE_IF_VALUE = 21;
CAPABILITY_MAP_CONTAINS_KEY = 22;
CAPABILITY_MAP_SET_TTL = 23;
CAPABILITY_MAP_REMAINING_TTL = 24;
CAPABILITY_MAP_FINITE_TTL = 25;
CAPABILITY_MAP_FILTERED_EVENTS = 26;
CAPABILITY_MAP_EVENT_VALUES = 27;
CAPABILITY_MAP_RETAINED_OUTCOMES = 28;

// Handshake
uint32 max_response_bytes = 16;

// HandshakeAck
uint32 max_response_bytes = 16;

// ResponseMeta
MapCertainty map_certainty = 16;

// InvocationRequest.oneof operation
MutateRequest mutate = 120;
ContainsKeyRequest contains_key = 121;
RemainingTtlRequest remaining_ttl = 122;

// InvocationResponse.oneof result
MapMutationResult map_mutation = 120;
ContainsKeyResult contains_key = 121;
RemainingTtlResult remaining_ttl = 122;

// ClientEnvelope.oneof message
MapSubscribe map_subscribe = 32;

// ServerEnvelope.oneof message
MapEvent map_event = 32;
MapSubscriptionAck map_subscribed = 33;
```

Новый вариант подписки в конверте исключает опасный случай, когда старый обработчик `Subscribe` проигнорирует неизвестный фильтр и подпишет клиента на более широкий набор данных.

**Новые сообщения**

```proto
message MapMarker {}

message MapTtl {
  oneof directive {
    MapMarker preserve = 1;
    MapMarker eternal = 2;
    uint64 expire_after_ms = 3;
  }
}

message MapValueWrite {
  bytes value = 1;
  MapTtl ttl = 2;
}

message MapCompareWrite {
  bytes expected = 1;
  bytes value = 2;
  MapTtl ttl = 3;
}

message MapSetTtl {
  MapTtl ttl = 1;
}

message MutateRequest {
  bytes key = 1;
  bool retained_only = 2;
  oneof operation {
    MapValueWrite put_if_absent = 10;
    MapValueWrite get_and_put = 11;
    MapMarker get_and_remove = 12;
    MapValueWrite replace_if_present = 13;
    MapCompareWrite replace_if_value = 14;
    MapSetTtl set_ttl = 15;
  }
}

message ContainsKeyRequest {
  bytes key = 1;
}

message RemainingTtlRequest {
  bytes key = 1;
}

enum MapTransition {
  MAP_TRANSITION_UNSPECIFIED = 0;
  MAP_TRANSITION_INSERTED = 1;
  MAP_TRANSITION_REPLACED = 2;
  MAP_TRANSITION_REMOVED = 3;
  MAP_TRANSITION_PRESENT = 4;
  MAP_TRANSITION_ABSENT = 5;
  MAP_TRANSITION_MISMATCH = 6;
}

enum MapCertainty {
  MAP_CERTAINTY_UNSPECIFIED = 0;
  MAP_CERTAINTY_NOT_APPLIED = 1;
  MAP_CERTAINTY_APPLIED_ACKNOWLEDGED = 2;
  MAP_CERTAINTY_APPLIED_ACK_UNKNOWN = 3;
  MAP_CERTAINTY_OUTCOME_UNKNOWN = 4;
}

message MapVersion {
  optional uint32 partition_id = 1;
  optional uint64 epoch = 2;
  optional uint64 partition_version = 3;
  optional uint64 entry_version = 4;
  uint64 namespace_generation = 5;
}

message MapTtlState {
  oneof state {
    MapMarker absent = 1;
    MapMarker eternal = 2;
    uint64 expires_in_ms = 3;
  }
}

message MapMutationResult {
  MapTransition transition = 1;
  bool applied = 2;
  optional bytes previous = 3;
  bool expired_before_operation = 4;
  MapVersion version = 5;
  MapTtlState ttl = 6;
}

message ContainsKeyResult {
  bool present = 1;
  bool expired_before_operation = 2;
  MapVersion version = 3;
}

message RemainingTtlResult {
  MapTtlState ttl = 1;
  bool expired_before_operation = 2;
  MapVersion version = 3;
}

enum MapEventKind {
  MAP_EVENT_KIND_UNSPECIFIED = 0;
  MAP_EVENT_KIND_ADDED = 1;
  MAP_EVENT_KIND_UPDATED = 2;
  MAP_EVENT_KIND_REMOVED = 3;
  MAP_EVENT_KIND_EXPIRED = 4;
  MAP_EVENT_KIND_EVICTED = 5;
  MAP_EVENT_KIND_INVALIDATED = 6;
}

message MapSubscribe {
  uint64 subscription_id = 1;
  string tenant = 2;
  bytes map_prefix = 3;
  optional bytes exact_key = 4;
  repeated MapEventKind kinds = 5;
  bool include_value = 6;
  uint64 resume_watermark = 7;
}

message MapSubscriptionAck {
  uint64 subscription_id = 1;
  uint64 watermark = 2;
  uint64 namespace_generation = 3;
  ResponseMeta meta = 4;
}

message MapEvent {
  uint64 subscription_id = 1;
  uint64 watermark = 2;
  bytes key = 3;
  MapEventKind kind = 4;
  MapVersion version = 5;
  bytes mutation_id = 6;
  optional bytes value = 7;
  bool residency_degraded = 8;
}
```

`retained_only` — узкое требование получить уже доказанный исход. Оно отделяет повтор после потери ответа от первой отправки, в том числе при перезапуске локального процесса. При `true` без ID вернуть `invalid_argument`. При отсутствии доказанного исхода никогда не запускать новую мутацию. Это поле не входит в digest самой операции.

Для сообщения с новой мутацией обязательны выбранная операция и требуемая директива TTL. Согласованные значения по умолчанию подставляет SDK до сериализации. Отсутствие `oneof`, неизвестный вид, невозможная комбинация и `ExpireAfter(0)` отвергаются до исполнения.

`optional bytes previous` и `optional bytes value` различают пропущенное поле и присутствующие пустые байты. Не использовать проверку `is_empty()` для определения присутствия.

Виды `Added`, `Updated`, `Removed`, `Expired`, `Evicted` выдавать только при доказанном переходе. Неизвестный вид изменения при известном ключе проецировать в `Invalidated`. При потере непрерывности использовать существующие `EventGap`, `EventGapDetails`, `PartitionGap`, `EventGapReason`. Не скрывать gap фильтром событий.

`mutation_id` — непрозрачный идентификатор подтверждённого изменения, одинаковый при повторном чтении записи истории. В распределённом профиле использовать digest сертификата. В локальном — уникальное сочетание поколения экземпляра и версии события в фиксированном представлении. Не передавать пользовательский `idempotency_key`.

**Согласование.**

1. `Handshake.generation`, внешний `generation` и выбранное поколение должны совпадать. Не выбирать поколение по `preferred_generation` без полноценного нового рукопожатия.
2. Сервер формирует `accepted = requested ∩ supported(profile, generation)`. Для 5/6 новые номера запрещены даже при ручной отправке.
3. Старые обязательные capabilities SDK и новые необязательные возможности разделить. Существующие проверки `validate_handshake` и Java `accepted.containsAll` сейчас считают всё запрошенное обязательным.
4. Сохранить принятый набор и предел в состоянии конкретного соединения. Проверять также на сервере перед мутацией и регистрацией слушателя.
5. Для поколения 7 с новой возможностью клиент сообщает ненулевой `max_response_bytes`. Сервер возвращает минимум клиентского предела, своего предела gRPC и 8 МиБ. ACK с нулём или превышением предложенного предела не даёт права на новые методы.
6. Для `ExpireAfter` дополнительно требуется `MAP_FINITE_TTL`. Для ID и `retained_only` требуется `MAP_RETAINED_OUTCOMES`. Для `include_value` требуется `MAP_EVENT_VALUES`.
7. При переподключении повторить все проверки. Изменение `cluster_id`, несовместимое поколение, отказ аутентификации или исчезновение обязательной возможности терминальны.
8. Не объявлять весь набор при готовности одной операции. Отсутствующая возможность даёт `Unsupported` до создания pending-вызова в SDK.

### 4.6. HC/1 v5

Текущая версия — 4, минимальная — 1. Формат `u32 body_len_be | u16 protocol_version_be | postcard payload` сохранить. `body_len` включает версию.

В `P/lib.rs` добавить `MAP_PROTOCOL_VERSION: u16 = 5`, поднять верхний предел до 5. `REDIS_LOCK_PROTOCOL_VERSION` остаётся 4. Для четвёртой версии закрепить старую раскладку отдельными `WireMessageV4`, `RequestV4`, `ResponseV4` либо доказанным эквивалентным кодеком. Ветки v1–v3 не переписывать.

Новые варианты добавлять только в конец текущих перечислений.

```rust
pub enum MapTtlDirective {
    Preserve,
    Eternal,
    ExpireAfter { ttl_ms: u64 },
}

pub enum MapMutationRequest {
    PutIfAbsent { value: Vec<u8>, ttl: MapTtlDirective },
    GetAndPut { value: Vec<u8>, ttl: MapTtlDirective },
    GetAndRemove,
    ReplaceIfPresent { value: Vec<u8>, ttl: MapTtlDirective },
    ReplaceIfValue {
        expected: Vec<u8>,
        value: Vec<u8>,
        ttl: MapTtlDirective,
    },
    SetTtl { ttl: MapTtlDirective },
}
```

```rust
// ClientRequest, новые индексы postcard 21–23
Mutate {
    ns: Namespace,
    key: StructuredKey,
    operation: MapMutationRequest,
    retained_only: bool,
},
ContainsKey { ns: Namespace, key: StructuredKey },
RemainingTtl { ns: Namespace, key: StructuredKey },

// ClientResponse, новые индексы postcard 17–19
MapMutation { outcome: MapMutationResult },
ContainsKey {
    present: bool,
    expired_before_operation: bool,
    version: MapVersion,
},
RemainingTtl {
    state: TtlState,
    expired_before_operation: bool,
    version: MapVersion,
},
```

`MapMutationResult` в протоколе содержит `transition`, `applied`, `previous: Option<Vec<u8>>`, `expired_before_operation`, `version`, `ttl: TtlState`. Использовать существующие `TtlState::{Missing,Persistent,ExpiresIn}`. `MapVersion` повторяет поля согласованной формы HC/2. Коды старых ошибок не перенумеровывать.

Подтвердить индексы тестом до фиксации. Обновить `minimum_protocol_version`, `operation_name`, `ensure_message_supported_by_frame_version`, `encode_wire_message_for_version`, `decode_wire_message_for_version`, точные преобразования `TryFrom` и все исчерпывающие `match`.

**Публичный HC/1.** В [матрице](../../testing/imap/0.75/surface-equivalence.json#L56-L82) новые операции сейчас явно `unsupported`. Решение владельца требует HC/2. Поэтому в C формируем v5 для общего представления и кодеков, а на публичной границе HC/1 сохраняем явный `unsupported_operation` для новых вариантов. Внутренний вызов HC/2 проходит через проверенный dispatcher без этого ограничения. Не открывать внешний HC/1 случайно через общий `handle_wire_message`.

При дальнейшем расширении HC/1 отдельно изменить матрицу и дать реальные доказательства. Наличие варианта в Rust enum не является включением интерфейса.

Особое внимание `ClientWireMessage::protocol_version`, `VersionHandshake::default`, `ClientRequestEnvelope::new` и `crates/hydracache-client/src/lib.rs:299–305,656`. Старый сервер может отклонить сам внешний кадр v5 до переговоров. Сохранить поддерживаемый профиль открытия v4 для старых пар и явный выбор версии. Внутренние старые `OwnerCall` продолжают использовать прежнюю версию конверта.

### 4.7. Ключи и кодеки

Сохранить два существующих уровня представления.

1. `F/KeySpace.java` — физический ключ карты. Префикс `48 43 02 01`, затем длина имени `u16be`, затем UTF-8 имени, затем байты ключа. Имя непустое, не более 1024 байт UTF-8. Префикс блокировки не подходит для карты.
2. `S/hc2.rs::structured_key` — namespace `hc2`, один сегмент lowercase hex физических байтов. Проверка обратного преобразования в `S/imap_hc2_route.rs::decode_key`.
3. `C/grid/canonical_map_key.rs::CanonicalMapKey::encode` — авторитетное представление участника. `HCRK075\0`, длина арендатора `u32be`, арендатор, длина namespace `u32be`, namespace, поколение `u64be`, длина физического ключа `u32be`, ключ.
4. `S/imap_replicated_read.rs::ReplicaReadScope::locate` — действующее распределение `fnv1a64_bytes(frame) % 271` и хранение lowercase hex всего кадра.

Зарегистрировать `CANONICAL_MAP_KEY_FORMAT_VERSION = 1` для этого представления при регистрации нового контракта, без изменения уже вычисляемых байтов. Сохранить статус предварительных [эталонных векторов](../../testing/imap/0.75/canonical-key-vectors.json). Сейчас `Z/imap_contract.rs::validate_canonical_key` требует `unassigned` для производственных идентичностей этих векторов. Выделить запись о новом зарегистрированном формате и проверку соответствия отдельно, не выдавая предварительный файл за приёмку W10j.

Rust получает помощник `MapKeySpace::new(name)` с `prefix()`, `encode(key)` и `decode(physical_key)`. Базовые SDK по-прежнему могут передавать готовые физические байты. Java-фасад использует существующий `KeySpace`.

`null`, пустое имя, пустой физический ключ и пустой закодированный ключ фасада отклоняются. Пустое значение допустимо. Общий канонический кодек допускает пустые байты ключа там, где их разрешает конкретный интерфейс. Не расширять попутно старый HC/2.

Не нормализовать Unicode. Не использовать `hashCode`, сериализацию Java, локаль и платформенный порядок байтов. Проверять строгое кодирование UTF-8 и отсутствие подмены некорректной строки.

### 4.8. Пределы

| Ресурс | Предел и источник | Место проверки |
|---|---|---|
| Запрос HC/2 | 8 388 608 кодированных байт, `resource-bounds.json`, `serve_hc2_listener` | До исполнения, с учётом меньшего транспортного предела |
| Ответ HC/2 | Минимум согласованного предела и 8 388 608 байт | До установки изменения, включая полный `ServerEnvelope` |
| Входящий предел обоих SDK | По умолчанию 4 МиБ | Переговоры и клиентский декодер |
| Старый HC/1 | Настроенный `max_frame_bytes`, по умолчанию 1 МиБ | При кодировании и декодировании полного кадра |
| Новый ключ | До 1 048 576 физических байт | SDK и входной обработчик |
| Новое значение и expected | Каждое до 4 194 304 байт и не более настроенного `max_value_bytes` | До копирования и вызова backend |
| Значение участника | 128 КиБ, `S/imap_value_plane.rs::MAX_VALUE_BYTES` | Владелец и резерв, включая previous |
| Ключ участника | 64 КиБ **hex канонического кадра**, `MAX_KEY_HEX_BYTES` | После `route_key`, до записи |
| ID | 128 байт в SDK, 128 байт внутренней строки участника | Проверить обе формы до отправки и установки |
| Локальная таблица повторов | 4096 записей общей таблицы, 24 часа, `X/lib.rs:70–73` | Под существующим замком таблицы |
| Локальные исходы в байтах | 32 МиБ, `M/value_plane_service_lifecycle_075.rs::ServiceLimits::default().outcome_bytes` | До резервирования и сохранения исхода |
| Исходы участника | 128 полных исходов, 4096 ID вместе с маркерами на партицию | `PartitionJournal`, существующий порядок вытеснения |
| Квота арендатора | 4096 удерживаемых исходов, `dedup_entries_per_tenant` | До допуска новой идентичности, отдельно от ограничения партиции |
| Представления журнала | 8 представлений и 64 МиБ, `S/imap_value_view.rs` | `charge` и действующая резервация |
| Снимок | 256 МиБ, метаданные 4 МиБ, строка 1 МиБ, блок 64 КиБ | `admit_snapshot_growth`, `write_image`, установка |
| Дельты переноса | 128 записей, 4 МиБ, финальный участок 8 записей и 512 КиБ | `capture_delta`, отправка и восстановление |
| Внутренний HTTP-конверт | 2 МиБ, `MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES` | Реальное JSON + Base64 представление `send_value_message` |
| Очередь ответов HC/2 | 1 МиБ учётных разрешений | Сохранить прежнее правило одиночного большого кадра |
| Подписка | До 1024 ожидающих событий и действующие меньшие ограничения | Регистрация и постановка в очередь |
| Локальные данные слушателей | 16 МиБ совокупно, `ServiceLimits::default().listener_bytes` | Учитывать удерживаемые байты ключей и значений |
| История участника | Действующие 16 версий, верхняя граница контракта 4096 | Не расширять хранение без отдельного измерения |
| Подписки участника | 32 на участнике, по умолчанию 16 потоков на соединение | Существующие semaphore и настройки |
| Префикс и страница событий | 4096 байт, до 8 событий/позиций в действующем запросе | Регистрация, `EventPoll`, формирование страницы |
| Ожидание владельца | До 2 с на запись, до 500 мс на чтение и меньший остаток клиентского срока | Существующие пути записи и чтения |

32 и 16 МиБ — повторно используемые пределы действующей модели, которые предстоит закрепить в продуктовых проверках. Их пока нет в локальном backend. Не добавлять зависимость продуктового кода на testkit. Вынести общие константы в доступный продуктовый модуль или связать значения тестом соответствия.

Для member-профиля предел физического ключа вычисляется из фактической длины канонического кадра. При текущей форме это `2 × (28 + tenant_utf8 + namespace_utf8 + physical_key_bytes) <= 65536`. Не объявлять 64 КиБ пределом исходного бинарного ключа.

Публичные пределы не увеличивают существующие меньшие пределы профиля. Старая конфигурация `max_value_bytes = 16 МиБ` не разрешает новому методу обойти границу 4 МиБ.

### 4.9. Ошибки и определённость

Сохранить номера `StableErrorCode`. Для нового набора применять закрытый перечень безопасных `safe_detail`. Не передавать произвольный текст внутреннего исключения.

| Причина | HC/2 | `safe_detail` | Определённость |
|---|---|---|---|
| Неверное сочетание полей, срок, отсутствующий обязательный вариант | `InvalidRequest = 1` | `invalid_argument` | `NotApplied` |
| Отсутствие подтверждённой личности | `Unauthenticated = 2` | `unauthenticated` | `NotApplied` |
| Чужая область, чужая подписка | `Unauthorized = 3` | `tenant_mismatch` или `residency_denied` | `NotApplied` |
| Повтор ID с другим digest | `Conflict = 5` | `mutation_identity_conflict` | Новый запрос не применён |
| Превышение размеров | `QuotaExceeded = 6` | `key_too_large`, `value_too_large`, `request_too_large`, `response_too_large` | `NotApplied` |
| Таблица исходов заполнена | `QuotaExceeded = 6` | `idempotency_capacity_exhausted` | `NotApplied` |
| Исчерпаны байты локальных исходов | `QuotaExceeded = 6` | `resource_budget_exhausted` | `NotApplied` |
| Нельзя сохранить будущий снимок | `QuotaExceeded = 6` | `snapshot_capacity_exhausted` | `NotApplied` |
| Истёк срок до допуска | `DeadlineExceeded = 7` | `deadline_exceeded` | `NotApplied` |
| Нет доказанного владельца, часов или префикса | `Unavailable = 8` | `not_ready`, `stale_topology`, `repair_required` | По доказанной стадии |
| Изменение установлено, подтверждение резерва неизвестно | `Unavailable = 8` | `applied_ack_unknown` | `AppliedAckUnknown` |
| Ответ потерян, доказательства недостаточны | `Unavailable = 8` | `outcome_unknown` | `OutcomeUnknown` |
| Исход вытеснен, срок окна прошёл | `Unavailable = 8` | `outcome_unknown_dedup_expired` | `OutcomeUnknown` |
| Поколение, возможность или профиль не поддерживаются | `Unsupported = 9` | `unsupported_operation` | `NotApplied`, если вызов не отправлялся |
| Разрыв подписки | `GapRepairRequired = 10` или `EventGap` | `listener_gap` | Требуется восстановление |
| Неизвестный внутренний исход | `Internal = 12` | `internal_error` | Не обещать `NotApplied` после допуска |

Невыполненное условие, отсутствие при замене и присутствие при `putIfAbsent` — корректные ответы с `applied=false`. Не выдавать их за транспортные ошибки. Отсутствие значения у чтения не означает недоступность.

Успешная мутация локально получает `AppliedAcknowledged` после локального применения. Участник получает его после полного доказанного пути. У отрицательного результата `NotApplied` относится к записи, хотя сам исход с ID мог быть сохранён.

У старых ответов `map_certainty` отсутствует. У новых мутаций это поле обязательно. Существующие `RetryDirective` оставить с номерами `Never=1`, `SameConnection=2`, `ReconnectIdempotent=3`, `RepairRequired=4`.

`S/hc2.rs::from_dispatch_response` и `H/src/client.rs::response_success` сейчас скрывают большую часть деталей под общим текстом. Для новых операций добавить явное отображение перечисленных причин, сохранив старые правила отображения. Для Java сделать такое же ограниченное преобразование.

## 5. Повторы и события

### 5.1. Идентичность и сохранённый результат

Одна логическая мутация имеет неизменяемые канонические байты запроса. Digest включает тип операции, арендатора, проверенного клиента, namespace и его поколение, физический ключ, наличие и байты expected/value, вид TTL и целое число миллисекунд.

Использовать существующий SHA-256 и явное кодирование длины полей. Для новых вариантов зафиксировать версию представления и тестовые векторы. Оставить существующий `hash(&envelope.request)` старых операций неизменным.

Из digest исключить correlation ID, номер соединения, остаток времени, согласованный предел ответа, маршрут и `retained_only`. Они могут измениться при безопасном повторе. Номер первоначальной эпохи и версия установки хранятся вместе с доказательством результата.

| Случай | Действие |
|---|---|
| Первая отправка без ID | Допустима. После неоднозначной отправки автоматического повтора нет |
| Первая отправка с ID | Проверить область, digest, доступную ёмкость, срок и возможность сохранения |
| Совпали ID и digest, исход подтверждён | Вернуть первоначальный полный результат, даже если карта уже изменилась |
| Совпал ID, digest отличается | Терминальный конфликт |
| Есть соответствующий незавершённый запрос с ID | Разрешён только существующий доказанный путь завершения либо неопределённость |
| `retained_only=true`, подтверждения нет | `outcome_unknown` или `outcome_unknown_dedup_expired`, без новой установки |
| Удалённый маркер старой эпохи | Применить действующее ограждение эпохи. Отсутствие маркера не доказывает неприменение |
| Сервер перезапущен, локальная таблица потеряна | Повтор поиска исхода неизвестен. Запись заново не исполняется |
| Повтор на соединении с меньшим пределом ответа | Не применять повторно. Если результат не помещается, сохранить неопределённость первоначального вызова и сообщить ограничение представления |

`retained_only` устанавливает SDK только при повторе или явном запросе результата. При первой отправке значение `false`. Обычное повторное поступление того же ID в пределах действующего окна также должно вернуть сохранённый исход.

После потери ответа не вызывать `mutate(..., retained_only=false)` автоматически. Программный клиент получает явный способ повторного запроса исхода с теми же параметрами и ID. За пределами окна нельзя обещать бессрочное распознавание повторного использования идентификатора.

Идентичности нормализовать без неоднозначности. Текущий `S/hc2.rs::execute_invocation` кодирует произвольные байты в hex. В member-профиле 65 входных байт уже превышают предел внутренней строки в 128 байт. `scoped_identity` отдельно распознаёт `w10e:<epoch>:<nonce>`.

Для новых методов сохранить смысл `w10e` и его ограничение эпохи. Для непрозрачных ID использовать фиксированное представление digest области и исходного ID с отличимым префиксом. Не обрезать строку. Не позволять непрозрачному ID стать выданным номером эпохи. Передать одинаковое представление через прямой и пересланный маршруты.

Старые ключи повторов и маркеры не преобразовывать автоматически.

### 5.2. Два одинаковых анонимных запроса

Исходный опасный участок — `S/imap_value_plane.rs::prepare`, строки 2288–2297.

```rust
pending.key == input.key
    && pending.identity == input.identity
    && decision.request == input.fingerprint
```

Оба `identity` могут быть `None`.

**Отрицательный пример.** В карте `A`. Первый анонимный `getAndPut(B)` установил pending с `previous=A`, затем потерял ответ. Второй независимый клиент отправил такой же `getAndPut(B)`. Повторное использование pending выдаст ему чужое `A`. Для `putIfAbsent(B)` при пустой карте так можно сообщить о победе двум клиентам.

Для новых операций порядок такой.

```rust
if let Some(pending) = meta.pending_retry(prior, snapshot.epoch) {
    if input.operation.is_extended_map() {
        match (&pending.identity, &input.identity) {
            (Some(old), Some(new)) if old == new => {
                require_matching_digest(pending, input.fingerprint)?;
                // Далее только разрешённый путь того же вызова.
            }
            _ => return Err(before_apply()),
        }
    }
}
```

Не обходить ещё не разрешённый pending через отрицательное решение без записи. Не передавать равную мутацию повторно в `install_with_batch` под видом нового анонимного вызова.

Когда pending уже покрыт сертификатом, считать его частью текущего состояния через `read_entry`. Новый анонимный вызов принимает самостоятельное решение над этим состоянием. Второй `getAndPut(B)` тогда возвращает `B`, а второй `putIfAbsent(B)` получает `present`.

Старый специальный путь анонимного PUT из PLAN-020 оставить прежним. Не присваивать искусственный пользовательский ID каждому анонимному вызову.

### 5.3. Классы повторов

| Операции | Класс из контракта | Поведение SDK |
|---|---|---|
| `contains_key`, `remaining_ttl` | `safe_read` | Повтор в оставшийся срок на подтверждённом соединении |
| `put_if_absent`, `get_and_put`, `get_and_remove`, `replace_if_present`, `conditional_replace`, `set_ttl` | `same_identity_only_after_admission` | После отправки только с прежним ID, неизменяемым запросом и проверкой сохранённого исхода |
| `entry_listener` | `repair_then_resubscribe` | Повтор регистрации один раз на поколение и явное восстановление после разрыва |
| Существующие Batch | Действующее правило | Новые варианты не добавляются |

Одна таблица в Rust с исчерпывающим `match` и одна в Java. Оба теста читают один [operation-contract.json](../../testing/imap/0.75/operation-contract.json). Не создавать отдельную копию JSON для каждого SDK.

Сохранить единый монотонный бюджет вызова между соединениями. Переподключение не добавляет новый полный таймаут. Не принимать запоздалый результат предыдущего поколения.

### 5.4. События

Использовать тот же исход, который определил изменение записи. Разрешённый набор значений — только текущее значение `Added` или `Updated`, только по явной просьбе и в границах политики. Прежнее значение в событиях не передавать.

Порядок обработки фильтра:

1. Проверить сертификат клиента и привязку арендатора к разрешённой области.
2. Проверить префикс карты целиком, включая magic, kind, длину и имя.
3. Проверить принадлежность `exact_key` этой карте. Сравнивать полные физические байты.
4. Применить множество видов событий. Пустое множество означает все доказанные виды.
5. Проверить разрешение на значение и размер кадра. По умолчанию доставлять только метаданные.
6. Продвинуть курсор источника через все проверенные версии, включая версии без события и несовпавшие фильтры.
7. Увеличить клиентский watermark только для доставляемого события. Не выводить разрыв из пропуска чужих или отфильтрованных изменений.

Для локальной шины разделить `message_id` источника и watermark конкретной подписки. При распределённой доставке сохранять `(partition, namespace_generation, version)` и проверять поколение владельца. Глобальный порядок между партициями не обещается.

При превышении разрешённого размера значения не передавать частичное значение. Если политика допускает только метаданные, передавать `residency_degraded=true`. Если клиенту обещано полное значение и его невозможно доставить, дать gap с требованием восстановления.

При `Lagged`, смене владельца без доказанной непрерывности, перезапуске, переполнении очереди, потере истории и неподтверждённом resume дать видимый gap. До явного `repair` не выдавать клиенту обычные события после разрыва. Отфильтрованный ключ, несовпадение условия и повтор сохранённого результата разрыва не создают.

Ремонт — явное действие вызывающего кода после авторитетного восстановления нужного ему состояния. Старое числовое значение watermark само по себе не доказывает непрерывность нового источника. Подписка не является долговечным журналом изменений.

## 6. Этап A. Прекратить молчаливую потерю TTL у старого CAS

**Первый продуктовый коммит PLAN-021.** Единственное решение — явный отказ старого CAS с ненулевым TTL до изменения данных.

### 6.1. Файлы и порядок

- `S/hc2.rs` — `dispatch_invocation_async`, `prepare_invocation`, `execute_invocation`, `admitted_distributed_operation`, `to_client_request`, модуль `tests`.
- `S/hc2_bulk.rs::normalize` — сохранить действующий отказ, добавить регрессию.
- `I/src/bin/hc2_java_interop_server.rs::apply_invocation` и обработка отправки события после вызова.
- [COMPAT](../../COMPAT.md) — датированное уточнение старого CAS без смены поколения.
- `F/HydraMap.java` — документация существующего четырёхаргументного метода до E.

Начать с воспроизведения на действующем локальном dispatcher. Записать `A` с конечным сроком, выполнить успешный CAS `A → B` с другим положительным TTL, прочитать значение и срок. Проверить ветки с tenant isolation и без неё.

Ввести небольшую проверку, общую для одиночной операции и предварительного просмотра элементов Batch.

```rust
fn unsupported_legacy_cas(op: &invocation_request::Operation) -> bool {
    matches!(
        op,
        invocation_request::Operation::CompareAndSet(cas)
            if cas.ttl_ms != 0
    )
}
```

В `dispatch_invocation_async` поставить проверку после обязательной валидации запроса и до `execute_invocation`. Для локального Batch проверить наличие такого CAS **до начала цикла исполнения**. Вернуть терминальную ошибку верхнего уровня, как при действующем отказе распределённого `normalize`.

В `to_client_request` оставить защиту от случайного преобразования неподдерживаемой формы. Не полагаться на строковый `Err(detail)`, который сейчас превращается в `InvalidRequest`. Публичный путь должен возвращать именно `StableErrorUnsupported` с `RetryDirective::Never`.

Нулевой CAS, обычный PUT с конечным TTL и существующие ошибки остальных операций не менять. `admitted_distributed_operation` продолжает отклонять ненулевой CAS даже при наличии chrony.

В interop peer проверять запрос до изменения `Store`. Учесть, что сейчас `emit_matching_events` вызывается после каждого invocation и выбирает последний ключ из карты. Отказ не должен создавать ложного события.

### 6.2. Java до и после E

До E вызов `HydraMap.replace(key,expected,replacement,positiveDuration)` на исправленном сервере получает явный `UNSUPPORTED`. Не возвращать `false`, поскольку это означало бы несовпадение условия.

В E для положительного срока этот метод переходит на новый `replace_if_value` с `ExpireAfter`. При отсутствии поколения 7 или нужных возможностей отказ происходит до отправки. Нулевой срок и трёхаргументный метод остаются на старом CAS с прежней семантикой.

Старую комбинацию клиента с неисправленным старым локальным сервером исправить на сервере этой ветки невозможно. Зафиксировать ограничение в COMPAT. Обновлённые SDK отвергают положительный TTL на старом CAS до отправки, включая дробную положительную миллисекунду. Новое поведение не распространять на обычный PUT.

### 6.3. Проверка

| Тест | Ожидание |
|---|---|
| `S/hc2.rs::tests::plan021_legacy_cas_ttl_rejected_before_apply` | Совпадающее expected, TTL > 0, `Unsupported/Never`, прежние байты, срок и счётчик мутаций |
| `plan021_legacy_batch_cas_ttl_rejected_before_apply` | В начале пакета обычный PUT, в конце запрещённый CAS. Ни один элемент не применён |
| `plan021_legacy_cas_ttl_mismatch_also_rejected` | Неверное expected не маскирует неподдерживаемый TTL |
| `plan021_legacy_zero_cas_keeps_projection` | Совпадение даёт прежнее `applied=true` и вечную запись, несовпадение оставляет срок |
| `plan021_distributed_legacy_cas_ttl_is_always_unsupported` | Одинаковый отказ при включённом и выключенном источнике времени |
| `I/src/bin/hc2_java_interop_server.rs::tests::plan021_peer_rejects_legacy_ttl_without_events` | Нет изменения хранилища и события ни у одиночной операции, ни у пакета |

Срок проверять через существующее чтение `GetTtl` и управляемые часы. HC/2 `ValueResult.expires_at_unix_ms` в текущей проекции выставляется в ноль и не является доказательством отсутствия срока.

**Чувствительность.** На исходном коде первый и второй тесты должны обнаружить потерю TTL. После исправления временно перенести проверку пакета внутрь цикла. Тест с первым PUT обязан обнаружить частичное применение. Заменить `Unsupported` на `InvalidRequest` и убедиться, что проверка кода красная.

```powershell
cargo +1.94.0 test --locked -p hydracache-server --lib -- plan021_legacy_cas_ttl_rejected_before_apply --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- hc2::tests:: hc2::bulk:: --test-threads=1
cargo +1.94.0 test --locked -p hydracache-client-plane-spike --bin hc2_java_interop_server -- plan021_ --test-threads=1
cargo +1.94.0 check --locked -p hydracache-server -p hydracache-client-plane-spike --all-targets
cargo +1.94.0 clippy --locked -p hydracache-server -p hydracache-client-plane-spike --all-targets --all-features -- -D warnings
```

**Приёмка A.** Есть исходное воспроизведение, зелёная регрессия, отрицательный контроль, одинаковый отказ по всем четырём путям и сохранённые старые успешные байты.

**Остановка.** Изменился нулевой CAS, появился частично исполненный пакет, отказ изменил срок или результат превратился в `false`.

**Размер.** A1 — один небольшой коммит сервера с регрессиями и записью COMPAT. A2 — отдельный небольшой коммит согласования interop peer, если его нельзя провести в той же проверяемой правке. Генерации в A нет.

## 7. Этап B. Таблица решений и сохранение старой семантики

Зависимость — принят A. Цель B — подготовить W0, W1, W2 и W4 без изменения наблюдаемого поведения существующих операций после A.

### 7.1. B1. Закрепить контракт

Обновить:

- `D/operation-contract.json`, `surface-equivalence.json`, `retry-idempotency.json`, `resource-bounds.json`, `mutation-stages.json`, `test-registry.json`.
- [Таблицу расхождений](../../integrations/imap-compatibility-0.75.md) и [инвентаризацию W0](../../testing/imap/0.75/release-w0-inventory.md).
- `Z/imap_contract.rs::validate_operations`, `validate_surfaces`, `validate_retry`, `validate_test_registry` и `crates/xtask/tests/imap_contract_075.rs`.

Сохранить 40 существующих канонических ID. `replace(key,value)` соответствует `replace_if_present`, условная замена — `conditional_replace`, `remove(key)` — `get_and_remove`. Не заводить отдельный ID `ttl_changed`.

Уточнить ошибки для всех выбранных операций. Сейчас у ряда методов с возвратом значения указан `response_bytes`, но отсутствует `response_too_large` в собственном списке ошибок. Добавить проверку согласованности размера, результата и класса повторов.

Отделить целевую поддержку от фактически включённой. Сохранить отказы новых операций на публичном HC/1 и не менять RESP. Отразить различие между лабораторной моделью, новым локальным HC/2 и отключённым member-профилем.

Ввести проверку отсутствующего метода, повторяющегося идентификатора, отсутствующего теста, неподтверждённого заявления о поддержке и противоречивой политики TTL. Не отключать существующую проверку `production_enabled=false`.

### 7.2. B2. Выделить чистое решение

Файлы:

- `C/grid/map_mutation.rs`, `C/grid/mod.rs`, `C/lib.rs`.
- `C/grid/conditional.rs::SingleKeyConditionalStore::{compare_and_set,put_if_absent,replace_if_present,remove_if_value}`.
- `X/local_backend.rs::{handle_compare_and_set,handle_remove_if_value,handle_conditional_put}`.
- `X/lib.rs::{apply_compare_and_set,sync_conditional_record,cas_response}`.
- `S/imap_value_decision.rs::{WriteOp::request,needs_current,decide,Change::with_ttl}`.

Сначала выделить общие функции классификации состояния и проверки условия. Разделить неизменяемое решение и применяемое изменение.

```rust
let current = classify_entry(record, bounds)?;
let matched = condition_matches(&current, &operation);

if !matched {
    return unchanged_outcome(current, operation);
}

let expiry = resolve_expiry(operation.ttl(), &current, bounds)?;
let version = next_version.checked_add(1).ok_or(VersionExhausted)?;

build_outcome(current, operation, expiry, version)
```

Здесь `next_version` в наброске — исходный счётчик. Если вызывающий код уже передал рассчитанную следующую версию, второй раз не увеличивать.

Старые операции подключать через небольшие адаптеры. Сохранить:

- Проверки `ConsistencyLevel`, прежние ошибки lock service и метрики `cas_applied_total`, `cas_mismatch_total`.
- Порядок `sync_conditional_record`, допуска tenant и применения.
- Действующие правила `Expire(0)`, `Persist`, `CompareValueExpireMode`, `ExpireDue`.
- Отсутствие дополнительного чтения прежней записи у старого member PUT и DELETE, где `needs_current()` сейчас равно `false`.
- Возвращаемые старым HC/1 байты `CasMismatch.current`. Старый HC/2 по-прежнему проецирует их в булев результат.
- Отсутствие дополнительного чтения часов и выделения previous у старого локального PUT без TTL и ID.

Не вводить новый общий объект управления записью поверх обоих backend. Их замки, учёт и механизм применения отличаются. Общей должна быть логика решения.

### 7.3. B3. Независимый эталон

Использовать `M/value_plane_model_075.rs::MutationOperation`, `apply_operation`, `M/value_plane_service_075.rs::dispatch`, `expiry`, `publish_at` и `M/value_plane_differential_075.rs`.

Назначить отдельную проверку соответствия там, где две модели расходятся. Первичный тест должен содержать самостоятельно записанную таблицу из раздела 4.3. Нельзя вычислять ожидаемый результат той же функцией, которая проверяется.

Проверять после каждого шага байты, срок, версию записи, версию партиции, переход, предыдущие байты, учёт записей и байтов, вид события, отсутствие лишнего события и определённость.

### 7.4. Проверка B

| Файл и тест | Ожидание |
|---|---|
| `crates/hydracache/tests/map_mutation_075.rs::plan021_transition_table_is_complete` | Все строки таблицы, включая пустые байты, отсутствующую запись и tombstone |
| `plan021_preserve_keeps_absolute_deadline` | После двух замен при разном времени срок один и тот же |
| `plan021_preserve_cannot_insert` | Нет вставки при `getAndPut(Preserve)` и запрещённом `putIfAbsent(Preserve)` |
| `plan021_expiry_bounds_and_overflow_fail_closed` | Проверены обе границы интервала, отсутствие часов, ноль, дробная миллисекунда и переполнение |
| `plan021_set_ttl_is_replaced_and_updated` | Байты прежние, версия новая, ровно одно `Updated` |
| `plan021_previous_presence_is_not_length` | Пустое прежнее значение отличается от отсутствующего |
| `crates/hydracache-cluster-testkit/tests/map_mutation_differential_075.rs::plan021_sequences_match_independent_model` | Детерминированные последовательности смешанных операций совпадают после каждого шага |
| `crates/xtask/tests/imap_contract_075.rs::plan021_contract_rejects_missing_projection` | Удаление одного обязательного результата, теста или ограничения вызывает отказ |

**Чувствительность.** Подменить `Preserve` на `Eternal`, затем на `now + исходная длительность`. Подменить `>=` на `>` на границе срока. Принять `None` за пустые байты. Удалить событие `setTtl`. В каждом случае должен падать конкретный тест.

```powershell
cargo +1.94.0 test --locked -p hydracache --test map_mutation_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache --test conditional_writes --test conditional_tombstone --test tombstone_replication -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-client-transport-axum --lib --tests -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test imap_dispatch_characterization_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- imap_value_plane:: imap_value_journal:: hc2::tests:: --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-testkit --test map_mutation_differential_075 --test value_plane_model_075 --test value_plane_service_075 -- --test-threads=1
cargo +1.94.0 test --locked -p xtask --test imap_contract_075
cargo +1.94.0 xtask imap-contract-check --release 0.75
```

Перед B2 сохранить результат старых тестов на принятом A. После B2 повторить те же команды и сравнить фактические имена, результаты и старые тестовые файлы.

**Приёмка B.** Старые тесты проходят без изменения их исходников и ожиданий. Новая таблица полна. Проверка чувствительна к известным нарушениям. Ни одного нового сетевого номера или изменённого сохраняемого байта.

**Остановка.** Для зелёного результата потребовалось исправлять существующий тест, добавлять чтение на старый быстрый путь, менять старый TTL, порядок отказов, версии, метрики или поведение lock service. Сначала выделить причину и принять отдельное решение.

**Размер.** B1 — один коммит контрактов. B2 — чистая функция и её тесты отдельным коммитом, затем отдельные адаптеры embedded/local и member. B3 — один коммит дифференциальной проверки. Не смешивать выделение функции с включением новых операций.

## 8. Этап C. Версии, образцы байтов и протокол

Зависимость — приняты A и B. Новые возможности пока выключены.

### 8.1. C1. COMPAT и исходные образцы

До изменения protobuf и запуска генерации зарегистрировать в [COMPAT](../../COMPAT.md):

| Артефакт | Было | Предложенная новая форма |
|---|---|---|
| HC/1 | 1–4 | 1–5, сохранённый кодек v4 |
| HC/2 | 5–6 | 5–7, новые вызовы только в 7 |
| Ключ карты | Действующее предварительное кодирование | Зарегистрированная версия 1 без изменения байтов |
| Вызов владельца | `OWNER_CALL_VERSION=1` | v2 для новых форм и согласованной границы ответа |
| Репликация изменений | `Mutation::wire_version()` 1 или 2 | v3 для расширенных исходов и доказательства события |
| Область приватного журнала | `scope` с форматом 1 | Формат 2 при явном переходе на расширенную запись |
| Строка значения | Legacy и `JournalRecordV2` | Прежние строки, если их состав не меняется |
| История событий | Старый `ArchivedEvent` | Версионированная новая форма с видом и идентичностью |
| Внутренний опрос событий | `EVENT_SCHEMA=1` | v2 для новых фильтров и метаданных |
| Проверка однородности участников | `VALUE_WIRE_GENERATION=2` | 3 в расширенном тестовом профиле |
| Снимок и передача | Прежний корень и метаданные | Версионированный новый профиль метаданных и манифеста для расширенных исходов |

Для каждого — писатель, читатель, диапазон совместимости, отказ неизвестной версии, порядок обновления и граница отката. C закрепляет назначения. Реализация приватных форм и перехода журнала выполняется в F.

Сохранить исходные образцы:

- `I/tests/fixtures/hc2_generations_5_6.tsv` оставить неизменным.
- `I/tests/fixtures/golden/5/` и `golden/6/` дополнить недостающими образцами старых запросов, ответов, ошибок, старого CAS, Batch, подписок, gap и сессий.
- `crates/hydracache-client-protocol/tests/fixtures/` — старые кадры 1–4, включая варианты v4.
- `T/fixtures/plan021/legacy/` — байты старых строк журнала, metadata со `StoredDecision::{Legacy,Current,Certified}`, pending, архив событий, снимок и дельту.
- Для всех образцов сохранить источник, точный commit, длину и SHA-256. Получить их старым кодом до смены форматов.

Старые образцы впоследствии не перегенерировать новым кодом.

### 8.2. C2. Кодеки HC/1 и HC/2

Реализовать разделы 4.5–4.7.

`P/lib.rs`, `X/backend.rs::{validate_request,handle_wire_message}`, `X/lib.rs::request_namespace`, `crates/hydracache-client/src/lib.rs`. Проверить все переходы между старой и текущей раскладками. Кадр запроса и ответа использует согласованную версию. Данные v5 внутри v4 должны давать отказ до диспетчеризации.

`H/proto/hc2_contract.proto`, `H/build.rs`, `H/src/lib.rs`, `H/src/types.rs`, `H/src/client.rs`, `I/build.rs`, `I/tests/contract_schema.rs`, `I/tests/generation_compatibility.rs`, `I/src/bin/hc2_java_interop_server.rs`.

`S/hc2.rs::{serve_connection,prepare_invocation,dispatch_invocation_async,to_client_request,from_dispatch_response,server_envelope}`. Разобрать новые формы, но до D и F возвращать явный отказ.

```rust
fn permitted(
    generation: u32,
    accepted: &Capabilities,
    required: Capability,
) -> bool {
    generation == 7 && accepted.contains(required)
}
```

`SessionIdentity` сейчас хранит только два числа. Сохранить согласованные возможности и предел ответа рядом с ним в состоянии соединения. Не менять глобальную конфигурацию при переговорах одного клиента.

Нормализация новой операции должна выделять обязательный ответный бюджет без изменения её digest. Для передачи вниз добавить к `VerifiedClientRequest` проверенный контекст ответа. Существующие методы dispatcher сохранить как оболочки со старым поведением.

Время до исполнения и лимит ответа при проксировании передавать владельцу. Полный кодированный ответ возвращается исходному клиенту с correlation ID и поколением исходного соединения.

Предусмотреть проверку полной формы ответа до установки. Для простых новых protobuf-сообщений использовать существующий `prost::Message::encoded_len` над проекцией с разделяемыми байтами либо точный счётчик длины без создания полного буфера. Включить внешний конверт, теги, длины, `ResponseMeta`, версию и optional-поле с пустыми байтами. Для изменяемых полей внешнего конверта использовать доказанную верхнюю границу длины.

### 8.3. C3. Генерация и независимый обработчик

Сверить и обновить:

- `Z/client_schema.rs`, `Z/client_conformance.rs`, `Z/client_plane_generation.rs`, `Z/client_plane_compat.rs`.
- [Манифест публичного API](../../compatibility/hc2-sdk-api-v1.json), [манифест межъязыковых проверок](../../testing/hc2-client-conformance-v1.json).
- `sdks/java/hydracache-client-hc2/pom.xml`, `J/HydraCacheClientConfig.java`, `J/Capability.java`, `J/internal/GrpcHydraCacheClient.java`.
- Генерируемые сообщения, stubs и metadata в `sdks/python/hydracache-client-hc2/`.

Сейчас `client_schema.rs` жёстко требует поколение 6 у трёх SDK, а `client_conformance.rs` проверяет общий манифест поколения 6. Отделить общую сохранённую поверхность 5/6 от расширения 7 для Rust и Java. Сохранить прежние девять межъязыковых сценариев и добавить отдельные обязательные доказательства расширения. Python может продолжать открывать поколение 6. Не требовать у него новых публичных операций.

Для interop peer использовать самостоятельную реализацию шести вариантов и двух чтений. Проверять согласование возможностей, различие отсутствующего и пустого previous, отказ неизвестной операции, фильтры и порядок ответов. Не импортировать продуктовую функцию решения для вычисления ожидаемых результатов.

Rust и Java генерируются существующими средствами сборки. Не редактировать созданный код вручную и не добавлять `target` в Git.

### 8.4. Проверка C

| Тест | Ожидание |
|---|---|
| `I/tests/contract_schema.rs::plan021_descriptor_freezes_map_tags` | Все назначения раздела 4.5 и неизменность старых диапазонов |
| `plan021_old_generations_reject_extended_operations` | Поколения 5/6 с вручную добавленной новой возможностью не выполняют вызов |
| `plan021_generation_seven_needs_accepted_capability` | Поколение 7 без соответствующего ACK не даёт права на операцию |
| `plan021_map_outcome_preserves_empty_previous` | `None` и `Some([])` различаются при переходе между языками |
| `crates/hydracache-client-protocol/tests/versioned_codec.rs::plan021_v4_roundtrips_original_bytes` | Все старые кадры совпадают с закреплёнными образцами |
| `plan021_v5_operations_refuse_v1_to_v4` | Прямая кодировка и поддельный старый кадр отклоняются |
| `plan021_public_hc1_still_refuses_extended_map` | Публичный v5 даёт явный отказ согласно матрице |
| `plan021_response_budget_counts_entire_envelope` | `limit−1`, `limit`, `limit+1`, смена длины varint и пустое optional-поле |
| `WireCompatibilityTest.plan021ReadsRustGoldenMapFrames` | Java читает общие образцы, неизвестные формы не становятся успехом |
| `plan021_schema_and_sdk_profiles_do_not_claim_python_map_methods` | Проверка отличает новую схему от фактической поддержки метода Python |

**Чувствительность.** Переставить два старых варианта postcard, занять один зарезервированный тег, удалить обязательную возможность, принять ACK поколения 6 с новой возможностью, исключить длину внешнего конверта. Каждое искажение должно обнаруживаться отдельно.

```powershell
cargo +1.94.0 test --locked -p hydracache-client-protocol --tests
cargo +1.94.0 test --locked -p hydracache-client --test conformance
cargo +1.94.0 test --locked -p hydracache-client-transport-axum --test protocol_compat
cargo +1.94.0 test --locked -p hydracache-client-plane-spike --test contract_schema --test generation_compatibility
cargo +1.94.0 xtask client-plane-python-generate --write
cargo +1.94.0 xtask client-plane-generation-check
cargo +1.94.0 xtask client-schema-check
cargo +1.94.0 xtask client-plane-python-check
cargo +1.94.0 xtask client-plane-compat-check --manifest-only
cargo +1.94.0 xtask imap-contract-check --release 0.75
```

**Приёмка C.** COMPAT появился до генерации. Две чистые генерации дают одинаковые результаты. Старые образцы неизменны. Новые формы читаются обоими SDK. Обычный сервер ещё не рекламирует и не исполняет расширение.

**Остановка.** Потребовалось переписать старый образец, удалить старую проверку, изменить смысл старого сообщения или принять неизвестную операцию молча. При несовпадении Java и Rust в кодировании ключа остановить D и E до разрешения расхождения.

**Размер.** C1 — регистрация и образцы. C2a — HC/1. C2b — одно согласованное изменение схемы HC/2 с обязательными исправлениями компиляции и генерацией. C3 — самостоятельный peer и проверки совместимости. Владение `.proto` и генерацией у одного исполнителя.

## 9. Этап D. Локальный сервер и межклиентские события

Зависимость — C. Распределённые возможности остаются выключенными.

### 9.1. D1. Атомарное применение и версия

Файлы:

- `X/backend.rs::{dispatch_admitted_request,dispatch_static_admitted,dispatch_async_admitted}`.
- `X/local_backend.rs::{handle_request,with_admitted_store,handle_put,handle_compare_and_set,sweep_expired_entries}`.
- `X/lib.rs::{StoredValue,IdempotencyRecord,ClientSurfaceRetainedState}`.
- `C/multitenancy.rs::ConsumerIsolation::{admit_request,admit_put_if_committed,remove_entry,remove_entry_for_tenant}`.
- `S/hc2.rs::{execute_invocation,execute_normalized,from_dispatch_response}`.

Добавить `handle_map_mutation` и `handle_map_read` в существующий локальный backend. Применять решение под тем же `store`, который обслуживает старые GET, PUT и CAS.

Добавить версию записи и монотонный счётчик изменений локального экземпляра. Выделять версию под защитой текущего состояния. Не брать её из `next_message_id`: при отсутствии подписчиков он сейчас не увеличивается. Не использовать версию копии в lock service как универсальную версию карты.

Обновление локальной версии должно учитывать также успешные старые операции над этой записью. Иначе после старого PUT новая операция увидит устаревшую версию. Сохранить старые возвращаемые версии CAS, счётчики и событие прежней поверхности.

На новом пути не запускать безусловную предварительную очистку проверяемого ключа. Классифицировать его один раз в общей критической секции. Очистка обнаруженной просрочки, изменение записи и корректировка tenant-учёта должны иметь однозначного владельца.

```rust
let admission = validate_request_and_scope(request)?;
let mut outcomes = lock_outcomes_if_needed(&admission);
let mut isolation = lock_isolation_if_configured();
let mut store = self.lock_store();

let now = self.now_ms();
check_deadline(admission.deadline)?;
check_retained_outcome(&outcomes, &admission, now)?;

let current = inspect_record(&store, &admission.key);
let decision = decide_map_mutation(current, operation, (now, now), version)?;

check_response_budget(&decision, admission.reply_budget)?;
reserve_outcome_bytes(&outcomes, &decision)?;
admit_tenant_change(&mut isolation, &decision)?;
commit_map_change(&mut store, &decision);
retain_completed_outcome(&mut outcomes, &decision);
publish_committed_event(&decision);
```

Порядок в наброске важен. `check_retained_outcome` при подтверждённом повторе завершает вызов до нового решения. `admit_tenant_change` использовать через действующий механизм `admit_put_if_committed` там, где меняется значение. Не списывать дважды квоту запросов через `with_admitted_store` и вложенный `admit_put_if_committed`.

Локальный порядок замков — таблица повторов при необходимости → isolation → store → существующий lock service, если он нужен старому CAS. Не удерживать mutex во время `await` и отправки в клиентский поток.

Сейчас `dispatch_static_admitted` передаёт `transport_deadline: None`, хотя вызывающий код мог получить монотонный срок. Пробросить его для новых операций также через статическую ветку. Повторно проверить перед точкой применения.

### 9.2. D2. Локальные исходы и предел байтов

Расширить существующее владение `LocalClientDataBackend::idempotency_keys`. Не создавать вторую независимую таблицу.

```rust
enum RetainedResult {
    LegacyStored,
    Map {
        digest: [u8; 32],
        response: ClientResponse,
        charged_bytes: usize,
    },
}

struct IdempotencyRecord {
    expires_at_ms: u64,
    result: RetainedResult,
}
```

Ввести различимое пространство идентичностей новых операций с проверенной областью. Старый повтор PUT не должен получить исход новой операции и наоборот. Сохранить совместимость существующих записей `LegacyStored`.

Под тем же замком учитывать сумму уже удерживаемых байтов. Не обходить всю таблицу для вычисления суммы на каждом успешном запросе. При очистке, вытеснении, reset и завершении владения освобождать одну и ту же сумму.

Включить в учёт собственные байты идентичности, digest и payload сохранённого ответа. Фиксированный размер метаданных учитывать определённым одинаковым способом. Записать формулу в контракте. Диагностика должна разделять число исходов, байты идентичностей и байты результатов. Не выдавать логический размер за RSS.

Не сохранять отказ до допуска как успешное применение. Сохранять отрицательные `present`, `absent`, `mismatch`, если запрос имел ID. Повтор такого исхода после изменения записи обязан вернуть первоначальный результат.

Проверять общий предел 4096, предел арендатора и 32 МиБ до записи. Проверку полного кодированного ответа выполнять и при отсутствии ID.

### 9.3. D3. Общая шина событий

Файлы:

- `X/edge_state.rs::{subscribe_mutations,record_invalidation,record_mutation,publish_mutation,begin_tenant_subscription}`.
- `X/lib.rs::{ClientSurfaceMutationEvent,ClientSurfaceMutationSubscriber}`.
- `X/local_backend.rs` — места фактической установки и очистки.
- `C/multitenancy.rs::ConsumerIsolation` — добавить парное освобождение подписки.
- `S/hc2.rs::{serve_connection,emit_matching_events,mutation_event,StreamResourceGuard}`.

Расширить внутренние метаданные общей ограниченной шины доказанным видом, версией и необязательной разделяемой ссылкой на текущее значение с учётом байтов. Использовать `Bytes` или `Arc` без копии на каждого слушателя. Не удерживать значение, если доставка значений никому не нужна.

На новой подписке создавать tenant-scoped receiver через проверенный dispatcher. Сейчас `validate_tenant_identity` проверяет соответствие сертификата и арендатора только при настроенной isolation. Для новой межклиентской доставки требовать подтверждённую привязку или явно ограниченный одноарендаторный профиль. Одного поля `MapSubscribe.tenant` недостаточно.

Порядок изменения и передачи в ограниченную шину должен совпадать. Не отправлять сетевой ответ под замком записи. Не строить событие последующим GET, поскольку он может увидеть следующую версию.

Сохранить старую форму сообщений `Subscribe`, `CacheEvent` и поведения существующего API. Не доставлять одно изменение дважды через `mutation_event` и новую шину. Старые запросы, наблюдаемые новой подпиской, должны получить доказанный вид, а при недостаточной информации — консервативный `Invalidated`.

Подписка владеет регистрацией, разрешением количества, учётом байтов и задачей чтения. Реализовать единое освобождение через guard для:

- Ошибки регистрации и ошибки отправки ACK.
- Отписки и повторной отписки.
- Закрытия, отмены и переподключения.
- Переполнения и разрыва потока.
- Остановки и graceful drain.

В `ConsumerIsolation` сейчас есть `begin_subscription`, парной операции уменьшения счётчика нет. Добавить её без повторного списания квоты запроса. Обнуление всех подписок арендатора при закрытии одного клиента недопустимо.

### 9.4. D4. Локальное согласование возможностей

После успешных проверок D1–D3 разрешить новые capabilities только локальному профилю, который действительно поддерживает соответствующие гарантии.

`MAP_EVENT_VALUES` разрешать только при ограниченной доставке и проверенной области. `MAP_RETAINED_OUTCOMES` — только после D2. Разрешение одной возможности не должно автоматически открывать остальные.

В старом серверном пути `serve_connection` исключить новые номера из безусловного возврата `handshake.requested`.

### 9.5. Проверка D

Новые файлы `crates/hydracache-client-transport-axum/tests/map_operations_075.rs`, `map_outcomes_075.rs`, `map_events_075.rs`, `T/hc2_map_local_075.rs`. Внутренние проверки под замками рядом с владельцем состояния.

| Тест | Ожидание |
|---|---|
| `plan021_local_old_and_new_operations_share_one_key` | Старый PUT → новый replace → старый GET → новый remove работают с одной записью |
| `plan021_put_if_absent_has_one_winner` | Два одновременных клиента, один `inserted`, один `present`, одно событие |
| `plan021_replace_remove_has_legal_serial_order` | Результаты и итоговая карта соответствуют одному из допустимых порядков |
| `plan021_expiry_and_replace_do_not_resurrect` | Проверка до срока, на границе и после срока, одновременно с sweep |
| `plan021_rejected_mutation_preserves_tenant_usage` | При отказе прежние байты, срок, версия и учёт неизменны |
| `plan021_response_preflight_precedes_local_apply` | Уменьшенный предел ответа запрещает обмен до установки |
| `plan021_local_replay_retains_previous_and_ttl` | После следующих записей повтор возвращает исходные previous, версию и TTL |
| `plan021_local_negative_outcome_is_replayed` | Повтор проигравшего `putIfAbsent` после удаления не вставляет значение |
| `plan021_local_identity_conflict_is_terminal` | Изменение значения, expected, ключа или TTL вызывает конфликт в той же области ID |
| `plan021_local_outcome_byte_budget_is_released_once` | Границы 32 МиБ, число ID, истечение, reset и отсутствие утечки |
| `plan021_retained_only_never_executes_on_empty_table` | После потери таблицы нет повторного применения |
| `plan021_local_subscription_crosses_connections` | Клиент A подписан, клиент B изменяет тот же ключ, A получает одно событие |
| `plan021_map_filter_is_exact_and_tenant_scoped` | Соседняя карта, префикс ключа, другой вид и другой арендатор исключены |
| `plan021_listener_values_are_bounded_and_optional` | Метаданные по умолчанию, пустые байты присутствуют явно, старые значения отсутствуют |
| `plan021_listener_gap_suppresses_delivery_until_repair` | После переполнения виден gap, обычные события закрыты до восстановления |
| `plan021_subscription_resources_return_to_zero` | Все пути закрытия освобождают permit, tenant-счётчик и байтовую резервацию |

Для гонок использовать барьеры и управляемое время. Для давления на очередь задержать чтение подписчика, после чего доказать завершение записи по логическому сигналу до освобождения читателя.

**Чувствительность.** Разделить проверку и запись между двумя захватами store. Удалить проверку digest. Проверять размер после записи. Сформировать событие из следующего GET. Заменить точное сравнение на `starts_with`. Убрать освобождение при ошибке ACK. Каждый дефект должен воспроизводиться отдельным тестом.

```powershell
cargo +1.94.0 test --locked -p hydracache-client-transport-axum --test map_operations_075 --test map_outcomes_075 --test map_events_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-client-transport-axum --test imap_backend_contract_075 --test mutation_events --test native_semantic_concurrency_074 --test retention_bounds_071
cargo +1.94.0 test --locked -p hydracache-client-transport-axum --lib -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- hc2::tests:: plan021_ --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test hc2_map_local_075 --test imap_dispatch_characterization_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test hc2_memory_071
cargo +1.94.0 xtask imap-contract-check --release 0.75
```

**Приёмка D.** Обе ветки локального dispatcher, с isolation и без неё в допустимых профилях, совпадают по результатам. Два независимых соединения видят правильные изменения. Нет лишних событий, повторного применения, отрицательных счётчиков и удерживаемых ресурсов после закрытия.

**Остановка.** Недоказана область арендатора, прежнее значение получено вторым чтением, размер проверяется после установки, изменился старый fast path, образовался обратный порядок замков или медленный подписчик задерживает запись.

**Размер.** D1 — локальное решение и версия. D2 — таблица результатов и её учёт. D3a — проекция события в общую шину. D3b — серверная подписка и жизненный цикл. D4 — объявление проверенных возможностей. Один самостоятельный предмет проверки на коммит.

## 10. Этап E. Rust SDK, Java SDK и Java-фасад

Зависимость — контракт C. Реализацию SDK можно вести параллельно с D. Приёмка требует работающего D и живой межъязыковой проверки.

### 10.1. E1. Rust SDK

Файлы `H/src/{lib.rs,types.rs,client.rs,reconnect.rs,grpc.rs}`, `H/tests/{grpc_process.rs,reconnect_repair.rs}`, новые `H/tests/map_operations_075.rs`, `map_retry_075.rs`, `map_listener_075.rs`.

Публичные типы на основе `bytes::Bytes`, `Duration`, `Option`. Зависимости от сгенерированных типов в сигнатурах пользовательских методов не допускаются.

```rust
pub enum MapTtl {
    Preserve,
    Eternal,
    ExpireAfter(Duration),
}

pub enum RemainingTtl {
    Absent,
    Eternal,
    ExpiresIn(Duration),
}

pub struct MapVersion {
    pub partition_id: Option<u32>,
    pub epoch: Option<u64>,
    pub partition_version: Option<u64>,
    pub entry_version: Option<u64>,
    pub namespace_generation: u64,
}

pub struct MapMutationResult {
    pub transition: MapTransition,
    pub applied: bool,
    pub previous: Option<Bytes>,
    pub expired_before_operation: bool,
    pub version: MapVersion,
    pub ttl: RemainingTtl,
    pub certainty: MapCertainty,
}

pub struct MapPresence {
    pub present: bool,
    pub expired_before_operation: bool,
    pub version: MapVersion,
}

pub struct MapExpiry {
    pub ttl: RemainingTtl,
    pub expired_before_operation: bool,
    pub version: MapVersion,
}

pub struct MapEventFilter {
    pub map_prefix: Bytes,
    pub exact_key: Option<Bytes>,
    pub kinds: BTreeSet<MapEventKind>,
    pub include_value: bool,
}
```

Для событий добавить `MapEntryEvent` с полями новой формы, `MapSubscription` с чтением следующего события или gap, `repair`, `close`. Для recovering-варианта сохранить логический ID, параметры фильтра и подтверждённый watermark.

Одинаковые операции предоставить у `Hc2Client` и `RecoveringHc2Client`. Ниже `O = Option<RequestOptions>`, `R<T> = Result<T, ClientError>` используются только для сокращения записи.

```rust
async fn contains_key(&self, key: Bytes, options: O) -> R<MapPresence>;
async fn remaining_ttl(&self, key: Bytes, options: O) -> R<MapExpiry>;

async fn put_if_absent(&self, key: Bytes, value: Bytes, options: O)
    -> R<MapMutationResult>;
async fn put_if_absent_with_ttl(
    &self, key: Bytes, value: Bytes, ttl: MapTtl, options: O,
) -> R<MapMutationResult>;

async fn get_and_put(&self, key: Bytes, value: Bytes, options: O)
    -> R<MapMutationResult>;
async fn get_and_put_with_ttl(
    &self, key: Bytes, value: Bytes, ttl: MapTtl, options: O,
) -> R<MapMutationResult>;

async fn get_and_remove(&self, key: Bytes, options: O)
    -> R<MapMutationResult>;

async fn replace_if_present(&self, key: Bytes, value: Bytes, options: O)
    -> R<MapMutationResult>;
async fn replace_if_present_with_ttl(
    &self, key: Bytes, value: Bytes, ttl: MapTtl, options: O,
) -> R<MapMutationResult>;

async fn replace_if_value(
    &self, key: Bytes, expected: Bytes, value: Bytes,
    ttl: MapTtl, options: O,
) -> R<MapMutationResult>;

async fn set_ttl(&self, key: Bytes, ttl: MapTtl, options: O)
    -> R<MapMutationResult>;

async fn subscribe_map(
    &self, filter: MapEventFilter, resume_watermark: u64,
) -> R<MapSubscription>;
```

У recovering-клиента возвращать соответствующий `RecoveringMapSubscription`. Не менять текущие `subscribe`, `subscribe_with_values`, `SubscriptionEvent` и методы старого CAS.

Добавить типизированный способ повторного получения исхода `retry_map_mutation(request: MapMutationRequest, options: RequestOptions)`. В публичном типе запроса ключ и закрытый набор операций с `Bytes`. Требовать непустой ID. На проводе всегда `retained_only=true`.

В `ClientError` дать доступ к `map_certainty()` и типизированной причине нового отказа. Старые `code()`, `retry_advice()` и `safe_detail()` сохранить. Не превращать `applied_ack_unknown` в обычную повторяемую `Unavailable`.

Применять существующие `invoke`, `PendingGuard`, `next_correlation`, механизм Drop и discard позднего ответа. Проверку поколения, возможности, абсолютного бюджета и формы операции выполнять до регистрации pending.

Для восстановления добавить общий исчерпывающий `retry_class` и контролируемый путь повторной отправки. Старое `with_retry(retry_safe: bool, ...)` недостаточно для различения первой отправки и поиска результата. Передавать номер попытки или отдельный признак повторного вызова, сохранив старое поведение остальных методов.

### 10.2. E2. Java SDK

Файлы `J/HydraCacheClient.java`, `HydraCacheClientConfig.java`, `Capability.java`, `RequestOptions.java`, `HydraCacheException.java`, `RecoveringHydraCacheClient.java`, `J/internal/GrpcHydraCacheClient.java`.

Новые пользовательские типы в `io.hydracache.client.hc2`, без ссылок на `internal.wire`.

```java
public sealed interface MapTtl {
  record Preserve() implements MapTtl {}
  record Eternal() implements MapTtl {}
  record ExpireAfter(Duration duration) implements MapTtl {}
}

public sealed interface RemainingTtl {
  record Absent() implements RemainingTtl {}
  record Eternal() implements RemainingTtl {}
  record ExpiresIn(Duration duration) implements RemainingTtl {}
}

public record MapVersion(
    OptionalInt partitionId,
    OptionalLong epoch,
    OptionalLong partitionVersion,
    OptionalLong entryVersion,
    long namespaceGeneration) {}

public record MapMutationResult(
    MapTransition transition,
    boolean applied,
    Optional<byte[]> previous,
    boolean expiredBeforeOperation,
    MapVersion version,
    RemainingTtl ttl,
    MapCertainty certainty) {}

public record MapPresence(
    boolean present,
    boolean expiredBeforeOperation,
    MapVersion version) {}

public record MapExpiry(
    RemainingTtl ttl,
    boolean expiredBeforeOperation,
    MapVersion version) {}
```

Скопировать массивы в конструкторе и при выдаче. Для содержащих массивы публичных типов определить `equals` и `hashCode` по содержимому. `Optional<byte[]>` не обеспечивает неизменяемость вложенного массива.

Использовать статические фабрики `MapTtl.preserve()`, `eternal()`, `expireAfter(Duration)`. Проверять ненулевую точную длительность в конструкторе и при преобразовании полученных сообщений.

Методы интерфейса ниже показаны в краткой записи. `Future<T>` означает `CompletableFuture<T>`.

```java
Future<MapPresence> containsKey(byte[] key, RequestOptions options);
Future<MapExpiry> remainingTtl(byte[] key, RequestOptions options);

Future<MapMutationResult> putIfAbsent(
    byte[] key, byte[] value, RequestOptions options);
Future<MapMutationResult> putIfAbsent(
    byte[] key, byte[] value, MapTtl ttl, RequestOptions options);

Future<MapMutationResult> getAndPut(
    byte[] key, byte[] value, RequestOptions options);
Future<MapMutationResult> getAndPut(
    byte[] key, byte[] value, MapTtl ttl, RequestOptions options);

Future<MapMutationResult> getAndRemove(
    byte[] key, RequestOptions options);

Future<MapMutationResult> replaceIfPresent(
    byte[] key, byte[] value, RequestOptions options);
Future<MapMutationResult> replaceIfPresent(
    byte[] key, byte[] value, MapTtl ttl, RequestOptions options);

Future<MapMutationResult> replaceIfValue(
    byte[] key, byte[] expected, byte[] value,
    MapTtl ttl, RequestOptions options);

Future<MapMutationResult> setTtl(
    byte[] key, MapTtl ttl, RequestOptions options);

Future<MapMutationResult> retryMapMutation(
    MapMutationRequest request, RequestOptions options);

Future<MapSubscription> subscribeMap(
    MapEventFilter filter, long resumeWatermark,
    MapEventListener listener);
```

Новые методы `HydraCacheClient` ввести через `default` с существующим явным `unsupported(...)`, если конкретная реализация не предоставляет их. Не перекладывать поддержку на пользовательские реализации интерфейса. Обе поставляемые реализации обязаны переопределить все новые операции.

В `GrpcHydraCacheClient` сохранить результат переговоров и проверять его до `invoke`. Отдельно валидировать новый результат, присутствие `previous`, версию, TTL и определённость. Закрыто обрабатывать неизвестные номера enum.

В `RecoveringHydraCacheClient` проверять класс повторов и поколение до каждого вызова. Перед первой асинхронной отправкой сделать неизменяемый снимок ключей, expected, value, ID и фильтра. Повтор с подменённым содержимым исходного массива запрещён.

Расширить `HydraCacheException` типизированной определённостью без нарушения существующих конструкторов. Восстановление подписки выполняется один раз на логическое поколение. Защитить от гонок `close` с повторной регистрацией и обратным вызовом предыдущего соединения.

### 10.3. E3. Java-фасад

Файлы `F/HydraMap.java`, `KeySpace.java`, новые `MapEntryFilter.java`, `MapEntryEvent.java`, `MapEntryListener.java`, при необходимости `MapListenerRegistration.java`. Старые `EntryListener` и `EntryEvent` сохранить.

```java
public boolean containsKey(K key);
public Optional<V> putIfAbsent(K key, V value);
public Optional<V> putIfAbsent(K key, V value, MapTtl ttl);

public Optional<V> getAndPut(K key, V value);
public Optional<V> getAndPut(K key, V value, MapTtl ttl);

public Optional<V> getAndRemove(K key);
public Optional<V> remove(K key);

public Optional<V> replace(K key, V value);
public Optional<V> replaceIfPresent(K key, V value, MapTtl ttl);

public boolean replaceIfValue(
    K key, V expected, V replacement, MapTtl ttl);

public boolean setTtl(K key, MapTtl ttl);
public RemainingTtl remainingTtl(K key);

public MapListenerRegistration addEntryListener(
    MapEntryFilter<K> filter, MapEntryListener<K,V> listener);
```

`replaceIfPresent(K,V,MapTtl)` и `replaceIfValue(K,V,V,MapTtl)` названы отдельно, чтобы не создавать неоднозначность существующих перегрузок `replace(K,V,V)` и `replace(K,V,V,Duration)`, особенно у карт с `V=Object` и вызовов с `null`.

Сохранить существующий положительный `Duration`-вариант через новое серверное действие:

```java
if (ttl.isZero()) {
  return await(client.compareAndSet(
      physicalKey(key), expectedBytes, replacementBytes,
      Duration.ZERO, options())).applied();
}
return await(client.replaceIfValue(
    physicalKey(key), expectedBytes, replacementBytes,
    MapTtl.expireAfter(ttl), options())).applied();
```

Отрицательный или неточный срок отвергать до отправки. Нельзя подменять отсутствие поддержки последовательностью CAS → `setTtl`.

`remove(K)` делегирует `getAndRemove(K)`. `Optional.empty()` означает только отсутствие живого прежнего значения. Не использовать `Optional.map` для тихого превращения `null`, возвращённого ошибочным кодеком, в отсутствие. При ошибке декодирования после подтверждённой мутации сохранить сведения о применении и не повторять запись.

`setTtl` возвращает `false` только для доказанного отсутствия. Для ошибки сервера бросает исключение с сохранённой причиной.

Фасад остаётся тонким адаптером. Все методы кодируют физический ключ один раз. Не добавлять отдельный кэш, обработчик повторов или механизм подписок фасада.

Для нового слушателя предусмотреть `repair` в отдельном расширенном типе регистрации либо добавить совместимый `default` к существующему интерфейсу. Старый вызов `addEntryListener(listener)` сохраняет текущую форму и доставку значений.

### 10.4. E4. Манифесты и потребители

Обновить согласованно:

- `sdks/java/hydracache-hazelcast-facade/src/main/resources/META-INF/hydracache/hazelcast-capabilities.properties`.
- `M/value_plane_capability_075.rs::SDK_OPERATIONS`.
- `Z/imap_capability_audit.rs::check_clean` и `crates/xtask/tests/imap_capability_audit_075.rs`.
- `tests/java-imap-benchmark/src/main/java/io/hydracache/imap/semantic/IMapCapabilityDescriptor.java::sdkActual`.
- Манифесты API и conformance, таблицу расхождений, JavaDoc и rustdoc, примеры потребителей.

Сейчас заявлены девять токенов IMap и пять FencedLock. Добавить отдельные токены новых методов и документировать разницу перегрузок. Проверять множество названий и сигнатуры, одного количества недостаточно. `wireCompatibility=false` и явные отказы неподдерживаемых API сохраняются.

### 10.5. Проверка E

| Тест | Ожидание |
|---|---|
| `H/tests/map_operations_075.rs::plan021_all_operations_use_one_invocation` | Ровно одна отправка на один новый метод |
| `plan021_generation_six_echo_cannot_enable_map` | Старый ложный ACK не открывает методы |
| `plan021_cancellation_discards_late_map_response` | До отправки отмена не меняет данные, после отправки нет ложного отрицательного исхода |
| `H/tests/map_retry_075.rs::plan021_retry_classes_match_operation_contract` | Совпадение с JSON по всем выбранным ID |
| `plan021_lost_response_retries_only_retained_identity` | Повтор использует исходные байты и `retained_only`, без ID повторов нет |
| `H/tests/map_listener_075.rs::plan021_recovery_registers_exactly_once` | После переподключения один слушатель, gap до repair, устаревшие события отброшены |
| `MapOperationsTest.allOperationsPreserveTypedOutcomes` | Java различает отрицательное условие, пустое значение, отсутствие и неизвестный исход |
| `MapRetryPolicyTest.matchesOperationContract` | Та же таблица повторов, включая неизменяемый снимок аргументов |
| `RecoveringHydraCacheClientTest.plan021LateCompletionCannotWin` | Прежнее поколение не завершает новый вызов |
| `HydraCacheFacadeTest.plan021ReplaceDurationUsesNewOperation` | Положительный срок идёт новым методом, ноль старым, нет fallback |
| `HydraCacheFacadeTest.plan021NullAndCodecFailuresAreExplicit` | Ошибочное кодирование до dispatch, ошибочное декодирование не повторяет запись |
| `BorrowedHazelcastExpectationsTest.plan021ExpirationDivergences` | Документированные различия срока покрыты тестами |
| `BorrowedHazelcastLiveInteropTest.plan021TwoClientsRaceAndFilterEvents` | Два реальных клиента, один победитель и точный фильтр |
| `T/hc2_map_local_075.rs::plan021_rust_and_java_share_map_and_previous_bytes` | Запись Rust, обмен Java, удаление Rust, одинаковые физические ключи и результаты |

**Чувствительность.** Вернуть возможность по одному номеру без поколения, заменить `retained_only` на повтор первой отправки, изменить Java-массив после постановки вызова, удалить клон результата, снять проверку позднего поколения, подменить `Optional.of(emptyBytes)` отсутствием. Отдельно проверить попытку реализации `getAndPut` двумя сетевыми вызовами.

```powershell
cargo +1.94.0 test --locked -p hydracache-client-hc2 --lib --tests
cargo +1.94.0 test --locked -p hydracache-client-hc2 --doc
cargo +1.94.0 xtask client-plane-rust-sdk-check
cargo +1.94.0 xtask client-plane-java-sdk-check
cargo +1.94.0 xtask imap-capability-audit --release 0.75
cargo +1.94.0 test --locked -p xtask --test imap_capability_audit_075
cargo +1.94.0 xtask borrowed-suite-check --suite hazelcast
cargo +1.94.0 xtask client-conformance --all-sdks
cargo +1.94.0 xtask client-package-check
cargo +1.94.0 xtask client-plane-compat-check --require-complete
```

Отдельно выполнить в окружениях JDK 17 и JDK 21, последовательно.

```powershell
java -version
mvn -version
mvn -B -ntp -f sdks/java/pom.xml verify
mvn -B -ntp -f sdks/java/pom.xml javadoc:javadoc
```

Для проверок реального процесса использовать производственный daemon через действующие механизмы xtask. Одна лишь работа с interop peer не закрывает E.

**Приёмка E.** Оба обычных и оба recovering-клиента поддерживают все заявленные методы. Сохранены старые дескрипторы. Подтверждены живые обращения, совместимость архивов, восстановление и отсутствие сгенерированных типов в публичной поверхности.

**Остановка.** Возникло расхождение Java/Rust, новая операция отправилась на неподдерживаемый сервер, потеря ACK превратилась в успех, SDK исполняет повтор без ID или фасад заявляет неподдерживаемую форму.

**Размер.** E1 — отдельно Rust API, затем восстановление и слушатели. E2 — отдельно Java API, затем recovering-клиент. E3 — фасад. E4 — согласование манифестов и внешние потребители. Один владелец изменений общих JSON и аудита.

## 11. Этап F. Распределённый путь при выключенной возможности

Зависимости — B и C, завершённые пересекающиеся изменения PLAN-020. Окончательная проверка использует E. Начать разработку и испытания до приёмки D5.

**Разделить две приёмки.** F-code подтверждает корректность реализованного пути при закрытой публичной возможности. F-enable — последующее разрешение эксплуатации после прохождения D5 и остальных обязательных ворот. Зелёный F-code не меняет статус F-enable.

### 11.1. F1. Закрытый маршрут

Файлы:

- `S/hc2.rs::{serve_connection,admit_public,admitted_distributed_operation,dispatch_invocation_async}`.
- `S/imap_hc2_route.rs::{operation_key,route_partition,execute_proven,execute_at_owner,receive_checked,execute}`.
- `S/imap_owner_read.rs::RaftOwnerReadBackend::read_at_proven`.
- `S/imap_value_plane.rs::{ValueBackend::execute,write_input,prepare}`.
- `S/grid_host.rs::{attach_value_backend,send_value_message,call_owner}`.
- `S/imap_ops.rs`, `S/imap_value_rebalance.rs`.

В рабочем member-профиле сервер не объявляет новые возможности и отклоняет вручную сформированные новые запросы до маршрутизации. Такой же контроль требуется на входе владельца. Отправка запроса напрямую во внутренний обработчик не должна обходить профиль.

Для испытаний использовать явный тестовый профиль, создаваемый только тестовой фабрикой. Обычная сборка и сборка со штатными диагностическими features должны сохранять запрет. Для межпроцессных испытаний использовать отдельный тестовый исполнитель из тестового target, запускающий тот же продуктовый маршрут и транспорт. Не добавлять незадокументированную переменную окружения, открывающую возможность в поставляемом daemon.

```rust
match &envelope.request {
    ClientRequest::Get { .. }
    | ClientRequest::ContainsKey { .. }
    | ClientRequest::RemainingTtl { .. } => {
        self.owner.read.read_at_proven(
            tenant, &envelope.request, deadline, Some(epoch)
        ).await
    }
    _ => {
        // Существующий путь авторитетной записи.
    }
}
```

В `operation_key` принять новые варианты только при допустимых namespace и форме ключа. Сохранить проверку principal, tenant, поколения узла, источника, адресата, эпохи, партиции и назначения владельца. Допускается не более одной пересылки.

Для новых `OwnerCall` добавить v2 с согласованным пределом ответа и данными области вызова. `OwnerReply` связывать с fingerprint полного вызова и проверять определённость. Старые вызовы и их fingerprint оставить v1. Не заменять `WriteOp::Put(_, None)` новой формой обмена.

Использовать соответствующий профиль проверки `VALUE_WIRE_GENERATION`. Не поднимать значение для старого профиля одним глобальным изменением, которое заблокирует работающий кластер без перехода формата.

Проверять совместимость каждого участника до записи новых байтов. Для вспомогательного тестового backend без `IMapOps` предусмотреть явное доказательство профиля тестовой фабрикой. Нельзя считать отсутствие проверяющего объекта производственным разрешением.

### 11.2. F2. Чтения и TTL

Сохранить `ReadIndex → проверка текущей эпохи и владельца → lane → prove_prefix → OwnerReadBarrier::lookup`.

В `S/imap_owner_read.rs` заменить внутренний выбор `ttl: bool` на закрытый режим чтения `Value | LegacyTtl | ContainsKey | RemainingTtl`. Сохранить поведение и диагностическую атрибуцию старого GET и старого GetTtl.

В `S/imap_value_plane.rs::JournalReadLane` выделить проверку метаданных из `read_live`. Она должна возвращать версию записи, доказанное состояние и остаток срока без формирования `ClientResponse::Value`.

Учитывать, что `ValueJournal::read_entry` сейчас клонирует запись подтверждённого pending либо декодирует строку целиком. Для `containsKey` не создавать дополнительный `Vec` значения и не передавать значение по сети. Если действующий формат требует декодирования всей строки для проверки целостности, сохранить проверку и отдельно измерить стоимость. Не вводить неподтверждённый индекс присутствия.

Примеры обязательного поведения:

- Нет кворума, неверная роль или непокрытый префикс — отказ, lookup не выполняется.
- Подтверждённый pending со значением учитывается до материализации.
- `outcome_only` не скрывает реальную строку.
- Истёкший срок с неподтверждённым tombstone не превращается в достоверное отсутствие.
- Запоздалый таймер после `replace(Preserve)` проверяет новую версию даже при неизменившемся deadline.
- Резерв не рассчитывает новый срок от времени получения сообщения.

Действующий `expire_batch` оставляет ограниченный обход и `WriteOp::ExpireDue`. Проверять `partition`, роль, версию, deadline и нижнюю границу времени перед выполнением. Не удалять данные таймером непосредственно из sled.

### 11.3. F3. Запись, повтор и ACK

Файлы `S/imap_value_decision.rs`, `S/imap_value_plane.rs::{write_input,write_inner,prepare,apply_replica,admits_mutation,check_installed,allows_installed}`, `S/imap_hc2_route.rs`.

Добавить `WriteOp::Map` с заимствованным представлением. Для всех шести новых мутаций `needs_current=true`. Проверить размеры обоих значений и ключа, включая expected.

Порядок внутри существующего пути:

1. Получить авторитетный ReadIndex и writer партиции.
2. Проверить срок, scope, текущую эпоху, роль, доказательство префикса и возможность promotion.
3. Проверить сохранённую идентичность, digest, маркер и ограничения `retained_only`.
4. Обработать незавершённый pending по разделу 5.2.
5. Прочитать сертифицированное состояние, получить одно наблюдение времени, вычислить авторитетный исход.
6. До установки проверить размер полного публичного ответа и внутреннего сообщения владельца, реплики и дельты. Проверить квоты.
7. Для отрицательного исхода без ID сохранить существующий путь без установки. Для отрицательного исхода с ID использовать `outcome_only`.
8. Сформировать `Mutation` с первоначальным исходом. Выполнить существующий `journal.install`, flush, доставку обязательным резервам и точную проверку ACK.
9. Предложить и наблюдать точный `PartitionValuePrefix`. Успех разрешён только при полном доказательстве и допустимом сроке ответа.
10. При изменении эпохи после установки вернуть `outcome_unknown`. Не запускать подтверждение PLAN-020.

```rust
let decision = decide_map_mutation(current, op, bounds, version)?;

check_reply_size(&decision, reply_budget)?;
check_internal_message_sizes(&decision, placement)?;
check_identity_capacity(&meta, identity)?;

if decision.change.is_unchanged() && identity.is_none() {
    return confirmed_observation(decision, prior);
}

let mutation = make_mutation(
    decision,
    prior,
    identity,
    fingerprint,
    placement,
)?;

journal.install(prior, mutation, true)
```

Нужные проверки вставлять в существующую последовательность `prepare`, сохраняя `with_value_write_fence`, `lane.writer`, `lane.storage` и границу flush. Не удерживать Raft mutex для сетевого ожидания или дополнительной генерации большого ответа.

Для `retained_proven` различать `Certified`, подтверждённый pending и старый `Current` без отдельного сертификата. Статус нового успешного распределённого исхода требует доказуемой связи с подтверждённым префиксом. Не восстанавливать ACK из совпадения текущих байтов.

В `write_inner` уже есть проверки `anonymous_put`, `strict_reply`, `reused_pending`. В `imap_hc2_route.rs::confirmable_put` подтверждаемая форма также ограничена. Обе границы оставить неизменными. Для новых операций проверять оставшийся срок на обычном пути, не включая механизм подтверждения анонимного PUT.

### 11.4. F4. Журнал, снимок и восстановление

Файлы:

- `S/imap_value_journal.rs::{Mutation,wire_version,certificate,CachedDecision,StoredDecision,PartitionJournal,materialize_pending,install_with_batch,certified_event,bind_scope}`.
- `S/imap_value_view.rs::{response_bytes,charge,decode}`.
- `S/imap_value_snapshot.rs::{write_image,validate_meta,admit_snapshot_growth,pending_row_size}`.
- `S/imap_value_delta.rs::{capture_delta,captured_deltas}`.
- `S/imap_value_repair.rs`, `S/imap_value_repair_owner.rs::{receive_repair,send_deltas}`.
- `S/grid_host.rs::send_value_message`.

**Использовать существующий исход.** `CachedDecision.response` получает `ClientResponse::MapMutation`. Не сохранять previous в `ReplicatedValueRecord` и не добавлять второй список исходов.

```rust
match response {
    ClientResponse::MapMutation { outcome } => {
        outcome.previous.as_ref().map_or(0, Vec::capacity)
    }
    // Существующие варианты сохраняются.
}
```

Проверить также `size_of::<StoredDecision>()`, вложенные выделения и pending. Новый вариант enum может увеличить размер всех экземпляров даже при отсутствии previous. Повторить измерение метаданных старого профиля.

`PartitionJournal::projected_snapshot_meta_bytes` уже считает JSON предполагаемого исхода. Проверить его на новых формах, включая значения из байтов `0xff`, максимальную длину ID и переход к маркеру. Не заменять проверку грубой оценкой `previous.len()`.

Дополнить допуск проверкой фактического размера локальной metadata со всем pending. Участник должен иметь возможность сохранить как саму незавершённую мутацию, так и будущий материализованный образ.

`S/grid_host.rs:2470–2499` сериализует запрос в JSON и затем в `ClusterOpaqueMessage` с Base64. Проверить кодированный размер до локальной установки для `ReplicaApply`, а также для `RepairStep::Delta`. Не считать 128 КиБ гарантией для двух массивов, служебных полей и оболочки. Использовать точное измерение или доказанную верхнюю границу. Превышение доступного размера должно быть до эффекта.

**Версии форматов.**

- `Mutation::wire_version()` сохраняет 1 и 2 для старых форм. Для нового результата и расширенных доказательств возвращает 3.
- Новые поля старых структур при чтении старых данных имеют `default` и пропускаются при старой сериализации. Нельзя менять последовательность полей старой JSON-формы, имя enum-варианта или принцип вычисления старого digest.
- У строки `JournalRecordV2` оставить формат 2. Она хранит sealed-запись и срок. Новый ответ находится в metadata и истории.
- В `bind_scope` расширенный формат 2 области журнала должен отличаться от старого `(1u16, tenant, namespace, generation)`. Старый читатель уже сравнивает точные байты области и обязан отказать при новом формате.
- Новую форму метаданных и снимка принимать только по зарегистрированной версии. Старый канонический снимок читать без изменения исходного корня. Перед обновлением metadata проверять старый digest и связь с требуемым префиксом.
- Не допускать, чтобы `serde(untagged)` воспринимал испорченное `Certified` как более слабый `Current`. Для новых форм проверять обязательность полей, принадлежность партиции, версию, тип исхода и согласованность previous.
- Обновление области журнала выполнять явной идемпотентной процедурой после резервной копии и исключения старых писателей. Обычный `open` старого профиля ничего не мигрирует.
- Сохранить действующий маркер прерванной установки снимка и проверку результатов публикации. Не обслуживать партицию до окончания восстановления.

**Квота арендатора.** 4096 идентичностей партиции не равны 4096 исходам арендатора. Не вводить неподтверждённый глобальный счётчик на одном узле. Для закрытого испытательного профиля допустимо консервативное статическое распределение существующего бюджета по 271 партиции с суммой не более 4096, проверяемое по сертифицированным исходам каждой партиции. Например, первые 31 партиция получают по 16 полных исходов, остальные по 15. Это предложение по ограниченному профилю, требующее явного отражения в W0 и испытания нагрузки на горячую партицию. Оно не меняет прежние пределы хранения журнала и не заменяет проверку 128/4096.

Если такой профиль оказывается неприемлемым по доступности или существующие результаты уже превышают выделенную долю, не удалять данные и не ослаблять предел. Остановить включение новых идентифицированных мутаций до принятия способа распределённого учёта. Старые записи и чтение доказанных исходов сохраняются. Проверки полного журнала выполнять независимо от уменьшенной квоты профиля.

### 11.5. F5. Распределённые события

Использовать `S/imap_value_journal.rs::{JournalEvent,ArchivedEvent,ArchivedMutation,certified_event}`, `S/imap_value_plane.rs::{event_progress,event_page}`, `S/value_plane_subscription.rs::{EventPoll,CertifiedEvent,EventPage,ClusterSubscriptionCoordinator,valid_page}`, `S/hc2.rs::start_cluster_subscription`.

Записать доказанный вид события вместе с решением и включить в digest новой формы. Запись архива должна различать:

- Версию `outcome_only`, через которую требуется продвинуть курсор без события.
- Подтверждённое изменение с известным видом.
- Старое изменение, для которого точный вид доказать невозможно.
- Действительное отсутствие истории.

У подтверждённого pending и материала в архиве должны совпадать вид, версия, mutation ID и значение. Проверять digest архивного события и отдельно digest его значения.

Для старого архива без доказательства Added/Updated использовать `Invalidated` или явный разрыв при невозможности безопасной проекции. Не угадывать вид по наличию `value_digest`.

В новых запросах `EventPoll` передавать точный фильтр и область доступа. Во внутреннем `event_progress` проверять фильтр после проверки канонического ключа. Не читать отдельное значение архива при `include_value=false` или заведомом несовпадении фильтра.

```rust
for version in after + 1..=through {
    let event = certified_event_metadata(partition, version, required)?;
    if let Some(event) = event {
        if filter.matches(&event) {
            events.push(project_checked(event)?);
        }
    }
}
return Progress { through, events };
```

При размере, не позволяющем отдать всю страницу, уменьшать `through` до последней полностью обработанной позиции. Если даже одно обязательное событие не помещается, выдавать gap. Не перескакивать через недоставленное совпавшее изменение.

`ClusterSubscriptionCoordinator::run` сейчас после gap может продолжить выдачу. Для нового режима приостановить обычную выдачу до явного восстановления. Перерегистрировать логическую подписку после смены топологии с проверкой `(partition, generation, watermark)`. История событий ограничена и может отсутствовать после переноса. Текущее состояние карты само по себе не восстанавливает пропущенные события.

### 11.6. F6. Испытания W9 и W10d

Новые тестовые модули подключать отдельно от изменяющихся тестов PLAN-020. Предлагаемые файлы `S/imap_map_operation_tests.rs`, `S/imap_map_replay_tests.rs`, `S/imap_map_event_tests.rs`, `T/imap_map_075.rs`, `T/support/imap_map_process.rs`.

| Тест | Ожидание |
|---|---|
| `plan021_member_capability_is_off_by_default` | Обычный сервер, ручной кадр и внутренний вызов не открывают новую операцию |
| `plan021_member_reads_require_authority` | Прямой и пересланный маршруты требуют ReadIndex, роли и нужного префикса |
| `plan021_member_contains_has_no_value_response` | В ответе и клиентских данных нет значения, включая максимальную запись |
| `plan021_member_expired_read_waits_for_certified_tombstone` | Чтение не сообщает ложное отсутствие до подтверждения удаления |
| `plan021_expiry_copies_owner_deadline_exactly` | У резерва один и тот же абсолютный срок при произвольной задержке доставки |
| `plan021_stale_expiry_ticket_cannot_delete_replacement` | Изменённая версия или срок исключают удаление |
| `plan021_two_anonymous_swaps_do_not_share_pending` | Второй вызов не получает первоначальное `previous` незавершённого первого |
| `plan021_two_anonymous_insertions_have_one_winner` | После разрешения pending существует один доказанный `inserted` |
| `plan021_identified_negative_decision_advances_only_prefix` | Исход сохранён, версия записи и события неизменны |
| `plan021_member_replay_survives_later_replacement` | Повтор возвращает исходный previous после следующего изменения |
| `plan021_member_unknown_after_epoch_change` | Новая операция не входит в подтверждение PLAN-020 даже при точном прежнем сертификате |
| `plan021_missing_or_wrong_backup_ack_never_succeeds` | Не хватает ACK либо неверны версия, digest, участник или эпоха |
| `plan021_lost_reply_and_promotion_preserve_certainty` | Новый владелец может выдать только доказанный сохранённый исход |
| `plan021_old_owner_cannot_write_after_promotion` | Старый владелец ограждён, его поздний ответ не принимается |
| `plan021_reply_and_replica_size_are_checked_before_install` | Оба ограничения независимо вызывают отказ до изменения журнала |
| `plan021_snapshot_growth_counts_previous_bytes` | Проверены границы метаданных, pending и сохранённого полного ответа |
| `plan021_retained_markers_survive_snapshot_and_delta` | После переноса старый ID не вызывает повторную установку |
| `plan021_legacy_journal_and_snapshot_remain_readable` | Старые данные, исходы и корни читаются с прежним смыслом |
| `plan021_future_or_corrupt_map_metadata_fails_closed` | Нет перехода на более слабый формат или обслуживания непроверенных данных |
| `plan021_filtered_progress_advances_without_matches` | Много несовпавших событий и `outcome_only` не вызывают ложного gap |
| `plan021_archived_and_pending_event_are_identical` | Материализация не изменяет событие и не создаёт дубля |
| `plan021_listener_promotion_requires_repair_on_history_loss` | Потеря истории видима до следующего события |
| `plan021_tenant_outcome_bound_survives_rebalance` | Суммарная квота и отказ при исчерпании сохраняются при смене владельца |
| `plan021_three_member_each_endpoint_matches_model` | Три реальных процесса в тестовом профиле, RF=2, полный набор вызовов через каждый вход |

Для W9 провести детерминированные остановки на границах `received`, `admitted`, `routed`, `owner_decided`, `owner_applied`, `visible_owner`, `replica_proved`, `acknowledged`, `responded`. Сверять [матрицу](../../testing/imap/0.75/mutation-stages.json) с фактическим порядком приложения этого backend. Не объявлять достижимой видимость неподтверждённого pending только ради совпадения со строкой общей матрицы.

На каждой доступной границе проверить:

- Чтение через владельца и через другой входной узел.
- Повтор с тем же ID, с изменённым payload и без ID.
- Отказ обязательного резерва, потерю транспорта и поздний ответ.
- Перезапуск владельца, promotion, восстановление и повторное подключение.
- Отсутствие повторной версии записи и повторного события.
- Сохранённую определённость клиентского результата независимо от фактического значения в карте.

Для истории использовать действующий механизм проверки допустимого порядка. Ошибочный успешный ответ должен обнаруживаться даже при правильных итоговых байтах.

**Чувствительность.** Вернуть сравнение `None == None` для старого pending. Отключить проверку полного ACK. Пересчитать TTL на резерве от времени приёма. Заменить `entry_version` на номер префикса при отрицательном исходе. Убрать previous из `charge`. Принять повреждённый `Certified` как `Current`. Не продвигать `through` при пустом списке. Подменить `Updated` на `Added`. Разрешить новый вызов обычному member-профилю. Каждая подмена должна давать отдельную причину отказа.

```powershell
cargo +1.94.0 test --locked -p hydracache-server --lib -- plan021_ --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan021_ --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- imap_value_journal:: imap_value_plane:: value_plane_subscription:: --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test imap_read_barrier_075 --test imap_read_barrier_validation_075 --test imap_replicated_read_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test imap_map_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache --test conditional_tombstone --test tombstone_replication
cargo +1.94.0 test --locked -p hydracache --features durable-value-store -- durable
cargo +1.94.0 test --locked -p hydracache-cluster-testkit --test value_plane_history_075 --test value_plane_dedup_075 --test value_plane_subscriptions_075
cargo +1.94.0 xtask imap-contract-check --release 0.75
```

Отдельный разрешённый процессный контур. Запускать по одному процессному сценарию с сохранением результатов. Не смешивать с работающими испытаниями PLAN-020.

```powershell
$env:HYDRACACHE_RUN_DAEMON_PROCESS_E2E = "1"
cargo +1.94.0 test --locked -p hydracache-server --test hc2_daemon_process -- member_hc2_has_no_node_local_fallback distributed_hc2_routes_public_requests_and_recovers_after_owner_kill --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test imap_replicated_read_075 -- --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test imap_map_075 -- plan021_three_member_each_endpoint_matches_model --nocapture --test-threads=1
```

После прогонов вернуть переменную окружения в прежнее состояние. Проверить фактическое исполнение дочерних процессов по сохранённой квитанции. Ранний возврат из теста при выключенной переменной не является доказательством.

**Приёмка F-code.** Код прямого и пересланного маршрутов выполнен с реальными владельцами, резервами, журналами, ремонтом и подписками в закрытом тестовом профиле. Обычный daemon и его штатные конфигурации новые возможности не открывают. Старые профили проходят свои регрессии.

**Остановка.** Новый запрос проходит публичный запрет, предыдущий результат другого анонимного вызова принят за свой, не доказано восстановление после promotion, утрачены старые байты, образ нельзя восстановить, событие вышло до сертификата, часы не ограждены или рост ресурсов не ограничен.

**Размер.** F1 — закрытый маршрут. F2 — чтения. F3a — авторитетное решение и защита pending. F3b — ACK и определённость. F4a — формат журнала. F4b — учёт, снимок и дельты. F4c — явный переход формата и восстановление. F5 — архив и фильтрация, затем отдельная правка восстановления слушателя. F6 — процессные сценарии и проверка истории.

Писатель новой формы не активировать даже в тестовом профиле до готовности читателей F4. При необходимости выполнить F4a перед интеграцией F3b. Каждый промежуточный коммит должен компилироваться и оставлять неполный путь закрытым.

## 12. Совместимость и откат

### 12.1. Матрица клиентов

Использовать [архивы HC/2](../../testing/hc2-compat/README.md), старый [манифест](../../testing/hc2-compat/v0.68-preview.1.json) и новые отдельные записи для проверяемых пакетов. Не заменять существующие файлы.

| Клиент | Сервер | Ожидание |
|---|---|---|
| Архивный Rust/Java 5 | Новый | Поколение 5, старые операции и сообщения, прежняя политика устаревания в совместимом профиле |
| Реальный Rust/Java 6 | Новый | Поколение 6, старые операции, CAS с ненулевым TTL явно отвергается |
| Python 6 | Новый | Старые данные, Batch, подписки и сессии в поддерживаемом профиле |
| Новый Rust/Java | Архивный 5 | Явный профиль 5, старые вызовы работают, новые не отправляются |
| Новый Rust/Java | Архивный 6 | Явный профиль 6, старые вызовы работают, ложный ACK новой возможности не принимается |
| Новый Rust/Java 7 | Новый локальный | Только подтверждённые операции и допустимые размеры |
| Новый Rust/Java 7 | Новый обычный member | Новые возможности отсутствуют, ручной вызов отвергается |
| Новый Rust/Java 7 | Закрытый тестовый member | Авторитетный путь F и сочетания с отсутствующей отдельной возможностью |
| Новый клиент | Замена соединения 5 → 6 → 7 и обратно | Новое рукопожатие, исключение поздних ответов, gap при утрате непрерывности |
| Любой | Будущее неизвестное поколение | Явный отказ, без исполнения |

Не обещать автоматический переход на старую версию при любой ошибке соединения. Существующие Rust и Java клиенты запрашивают точное поколение. Сохранить явный выбор 5/6 через настройки. Нельзя повторно открывать соединение со сниженным поколением после отказа проверки личности, кластера или безопасности.

Архивы старых daemon 5 и 6 уже присутствуют. Старый набор клиента в опубликованном манифесте относится к поколению 5. Для проверки архивного клиента 6 заранее закрепить реально собранные до C пакеты и их происхождение. Текущий исходный код с `protocol_generation=6` не заменяет архив старого SDK.

Сохранить существующую матрицу 0.68 отдельной проверкой. Расширить `client-plane-compat-check` для нового набора без переписывания исторических доказательств. Тесты смешанного подключения не доказывают совместимость форматов распределённого хранения.

### 12.2. Старые байты

Обязательны побайтовые проверки:

- HC/1 v1–v4 для ранее закреплённых сообщений, включая версии handshake и ответа.
- HC/2 5/6 для старых вариантов, ошибок, Batch, подписок и сессий.
- `OwnerCall` v1 и исходного `hash(&call)`.
- Старых `Mutation` и `PartitionValuePrefix.digest`.
- `JournalRecord` Legacy и V2, старых `StoredDecision`, архивных событий, снимков и подтверждённых дельт.

Старый запрос и сообщение с теми же значениями полей обязаны иметь прежние байты. Для ответа исправленного CAS меняется сам результат с ошибочного успеха на зарегистрированный отказ. Это документированное исправление A.

В Rust проверять декодирование и повторное кодирование эталона. В Java и Python проверять чтение общих эталонов и семантику. Различный допустимый порядок protobuf-полей у разных реализаций не считать изменением старого формата.

### 12.3. Порядок обновления

1. Сохранить закрытую согласованную резервную копию metadata, журналов значений, снимков и действующих служебных маркеров. Подтвердить возможность восстановления.
2. Поставить читателей старых и новых форм с выключенным новым писателем.
3. Проверить совместимость состава и поколений, старые операции, готовность и старые байты.
4. В закрытом испытательном профиле исключить старых писателей, выполнить явное обновление области журнала, проверить повторную процедуру после прерывания.
5. Проверить старый снимок → восстановление → новая операция → новый снимок → восстановление → перенос на другую копию → чтение первоначального исхода.
6. Проверить новый журнал старым читателем. Обязателен отказ до обслуживания данных.
7. Активацию рабочего профиля оформлять отдельно после приёмки F-enable.

Не смешивать приватный журнал W10d и общий `DurableValueStore`. В [COMPAT](../../COMPAT.md#075-staged-persistence-and-handoff) у общего хранилища собственные форматы и самостоятельная offline-миграция. PLAN-021 не меняет его формат автоматически.

### 12.4. Откат

До первой записи нового приватного формата допустимо выключить новые возможности и вернуть совместимый бинарный файл после проверки старого состояния.

После публикации нового формата запрещено запускать прежнего писателя на обновлённом журнале. Остановить приём новых операций, завершить или оградить незавершённые вызовы, сохранить диагностику, восстановить согласованную резервную копию всей необходимой группы и проверить кворум, роли, префиксы, TTL и исходы.

Откат из резервной копии имеет границу потери изменений после её создания. Не обещать восстановление последующих записей без доказанного способа переноса.

## 13. Порядок работ и пересечения

```text
PLAN-020 B2/B3 ───────────────────────────────┐
                                               │
A → B1 → B2 → B3 → C1 → C2 → C3               │
                               ├─ D1 → D2 ─┐   │
                               │      D3 → D4  │
                               ├─ E1 Rust ─┤   │
                               ├─ E2 Java → E3 │
                               │           ↓   │
                               │          E4   │
                               └───────────┴───┴→ F-code
                                                    │
                       D5 + OD-7 + доказательства ──┤
                       OD-2 для конечного TTL ──────┴→ F-enable
```

F1–F5 можно готовить после C и освобождения соответствующих файлов PLAN-020. Полная межъязыковая проверка F6 зависит от E4. Ожидание D5 не блокирует разработку и испытание F-code.

| Пара работ | Допустимо параллельно | Пересечение и порядок |
|---|---|---|
| PLAN-020 B3 и A | Да, после согласования владельца серверного файла | `S/hc2.rs` содержит участок трассировки `serve_connection`. A ограничить проверкой CAS и Batch |
| PLAN-020 B3 и B1 | Да | Общие `V`, `V0_75_RELEASE_READINESS.md`, `COMPAT.md` редактировать последовательно |
| PLAN-020 B2/B3 и B2 | Частично | Разрешены чистая функция, embedded и local. Серверные адаптеры согласовать с изменениями `imap_value_plane.rs` |
| PLAN-020 B3 и F | Пересекающиеся правки запрещены | `S/imap_value_plane.rs::write_inner`, `S/imap_owner_read.rs`, `S/imap_hc2_route.rs`, `S/imap_put_path.rs`, `S/imap_owner_read_m3.rs`, серверные фикстуры, `T/support/imap_m3_read_index_trace.rs` |
| C1 и подготовка старых архивов | Да, до смены схемы | Одно закреплённое состояние исходников и единый владелец образцов |
| D и E1/E2 | Да после C | Сервер и SDK в разных каталогах. Изменения protobuf только через владельца C |
| E1 и E2 | Да | Общие JSON, эталоны, `client_schema.rs` и `client_conformance.rs` объединяет один исполнитель |
| D1 и D2 | Нет для одного backend | `X/local_backend.rs`, `X/lib.rs`, порядок замков и общий объект исходов |
| D3 и F5 | Частично | Независимы локальная шина и архив. Общие `S/hc2.rs`, фильтр и сериализация событий при последовательной интеграции |
| E3 и E4 | Последовательно | `HydraMap.java`, манифест, `SDK_OPERATIONS`, Java descriptor и аудит |
| F3 и F4 | Частично | Контракт `Mutation`, `CachedDecision`, `install_with_batch`, `prepare`. Сначала согласовать читателей и точку допуска |
| F4 и измерения OD-7/M3 | Разные сборочные окна | Изменение размеров и владения памятью требует повторной проверки сравнимости результатов |

Нельзя одновременно менять один и тот же участок через независимые рабочие копии решений. При изменении базы повторить соответствующие регрессии. Не переписывать чужие тесты и не включать их изменения в собственный diff.

**Одна сборка за раз**, включая developer, tester и внешнюю проверку координатора. Параллельное чтение и подготовка независимых файлов не требуют параллельной сборки.

## 14. Критерии приёмки для tester и reviewer

Все критерии булевы. У каждого должны быть воспроизводимые доказательства. Невыполненный критерий остаётся открытым, даже если соседние проверки зелёные.

| ID | Этап | Что проверить | Условие приёмки |
|---|---|---|---|
| K1 | A | Исходная потеря TTL | Воспроизведена на прежнем локальном CAS с совпадающим expected |
| K2 | A | Одиночный и пакетный отказ | `Unsupported/Never` до изменений, включая первый элемент смешанного пакета |
| K3 | A | Совместимость | Нулевой CAS, PUT с TTL и старые успешные ответы сохранены |
| K4 | B | Полнота таблицы | Все операции, условия, состояние записи и переходы проверены |
| K5 | B | Директивы TTL | `Preserve` сохраняет абсолютный срок, `Eternal` очищает, неправильные длительности отвергнуты |
| K6 | B | Регрессия прежней семантики | Старые тесты зелёные без изменения их исходников |
| K7 | B | Независимый эталон | После каждого шага совпадают состояние, исход, срок, версия, учёт и событие |
| K8 | B | Машинный контракт | Проверки обнаруживают отсутствующую проекцию, тест, предел и неправильный класс повтора |
| K9 | C | Регистрация форматов | COMPAT и старые образцы предшествуют генерации |
| K10 | C | Теги и версии | Нет повторного использования старого или зарезервированного номера, новые варианты только HC/1 v5 и HC/2 7 |
| K11 | C | Согласование возможностей | Поколение, подтверждённая возможность и допустимый профиль проверяются обеими сторонами |
| K12 | C | Старые байты | Все закреплённые образцы читаются и прежние Rust-формы кодируются без изменений |
| K13 | C | Генерация | Два независимых прохода идентичны, Python сохраняет старую поверхность |
| K14 | C/D/F | Размер ответа | Полный конверт проверен до установки, включая границы и пустые байты |
| K15 | D | Общая карта | Старые и новые операции над одним ключом видят одно состояние |
| K16 | D/F | Конкуренция | Один победитель вставки, законный порядок replace/remove, нет воскрешения |
| K17 | D/F | Отрицательные условия | Нет изменения записи, срока и события, отличима версия сохранённого отрицательного исхода |
| K18 | D | Локальные исходы | Digest и полный результат сохраняются, пределы количества и байтов не превышаются |
| K19 | D/F | Повтор после изменения | Возвращены первоначальные previous, TTL и версия без повторного применения |
| K20 | D/F | Конфликт и вытеснение | Другой digest отвергнут, потерянный исход не исполнен заново |
| K21 | D/F | События | Доказанные виды, `setTtl → Updated`, ровно одно событие на изменение |
| K22 | D/F | Изоляция фильтров | Карта, точный ключ, вид, tenant и область доставки значения проверены |
| K23 | D/F | Ограниченная доставка | Медленный слушатель не задерживает запись, overflow видим, утечек после закрытия нет |
| K24 | E | Rust SDK | Обычный и recovering-клиенты предоставляют весь согласованный API без утечки protobuf |
| K25 | E | Java SDK | Оба клиента предоставляют все методы, массивы защищены, JDK 17/21 и внешние потребители проходят |
| K26 | E | `HydraMap` | Старые дескрипторы сохранены, положительный Duration использует новую операцию, `Optional` однозначен |
| K27 | E | Один вызов | Нет клиентской эмуляции GET → изменение и мутации → отдельный TTL |
| K28 | E | Повтор и отмена | Классы обоих SDK совпадают с JSON, один бюджет, нет повторов анонимной мутации |
| K29 | E | Восстановление подписки | Одна регистрация на поколение, gap видим, поздние события отброшены |
| K30 | E | Реальные комбинации версий | Проверены оба направления с подлинными архивами, включая Python 6 |
| K31 | F | Закрытая возможность | Обычный member не рекламирует и не исполняет новые операции через любой вход |
| K32 | F | Чтение | Отсутствие полномочий, времени или префикса никогда не превращается в `absent` |
| K33 | F | Анонимный pending | Два одинаковых независимых запроса не разделяют первоначальный исход |
| K34 | F | Репликация | Все обязательные ACK соответствуют точной мутации, сертификату, роли и эпохе |
| K35 | F | Смена эпохи | Новые операции не используют подтверждение PLAN-020, неизвестный исход сохранён |
| K36 | F | TTL и tombstone | Дедлайн одинаков на копиях, старый таймер, ремонт и перезапуск не воскрешают запись |
| K37 | F | Память и транспорт | Учтены previous, pending, metadata, сообщение реплики, снимок и дельта |
| K38 | F | Журнал | Старый журнал читается, будущий или повреждённый отвергается, переход повторяем |
| K39 | F | Снимок и перенос | Сохранены исходы, маркеры, версии, TTL и возможность безопасного восстановления |
| K40 | F | Подписка участника | Курсор продвигается при несовпадении, gap при потере истории и смене владельца |
| K41 | F | Квоты | Ограничения партиции и арендатора проверены раздельно при записи и переносе |
| K42 | F | W9 | История проверяет ответы и определённость на всех достижимых стадиях отказов |
| K43 | F | Живой профиль | Три реальных участника, RF=2, все входы, перезапуск и promotion в закрытом испытании |
| K44 | Все | Чувствительность | Для каждого этапа сохранён ожидаемый красный результат намеренного искажения |
| K45 | Все | Регрессии и доказательства | Зафиксированы источник, diff, команды, результаты, фактическое число тестов и независимое ревью |
| K46 | F-enable | D5 и OD-7 | Принят каркас с тремя daemon, RF=2 и измеренным бюджетом. Без этого возможность выключена |
| K47 | F-enable | OD-2 | Подтверждены источник времени и пределы неопределённости на целевых участниках. До этого конечный TTL в рабочем профиле выключен |
| K48 | После F | M3 | Живой M3 для исходного пути проходит с нулём неизвестных ответов отдельно для одного и двух писателей. Расширение подтверждения требует нового решения |

K1–K45 относятся к проверке реализации PLAN-021. K46–K48 нельзя закрывать результатами модульных тестов или решением начать разработку.

## 15. Общие команды и доказательства

Все команды выполнять из корня рабочего дерева в выделенном сборочном окне. При подготовке плана они не запускались.

```powershell
Get-Location
git rev-parse HEAD
git --no-optional-locks status --short --branch
git diff --stat
rustc +1.94.0 -Vv
cargo +1.94.0 -V
```

После каждого самостоятельного изменения выполнить проверки затронутых пакетов. Для итоговой границы:

```powershell
cargo +1.94.0 fmt --all -- --check
cargo +1.94.0 check --locked -p hydracache -p hydracache-client-protocol -p hydracache-client-transport-axum -p hydracache-client-hc2 -p hydracache-server -p hydracache-client-plane-spike -p hydracache-cluster-testkit -p xtask --all-targets
cargo +1.94.0 clippy --locked -p hydracache -p hydracache-client-protocol -p hydracache-client-transport-axum -p hydracache-client-hc2 -p hydracache-server -p hydracache-client-plane-spike -p hydracache-cluster-testkit -p xtask --all-targets --all-features -- -D warnings
cargo +1.94.0 xtask imap-contract-check --release 0.75
cargo +1.94.0 xtask imap-capability-audit --release 0.75
cargo +1.94.0 xtask client-schema-check
cargo +1.94.0 xtask doc-check
git diff --check
```

`cargo xtask verify`, полные нагрузочные испытания, `--ignored`, Docker, длительная аварийная проверка и квалификация M3 выполняются отдельно в соответствующих контурах. Не запускать их как побочный эффект точечной регрессии.

### 15.1. Что сохранять

Для каждого этапа отдельная запись в `D/od7-local-plan021/`. Исходные заключения архитекторов и оценку Claude оставить неизменными.

| Материал | Содержание |
|---|---|
| `README.md` | Точный HEAD, состояние поверх HEAD, границы проверяемого изменения, статус этапов и ссылки |
| `A/`–`F/` | Раздельные доказательства каждого этапа |
| `commands.md` | Команды, версии инструментов, код завершения, фактически выполненные тесты |
| `before.log`, `after.log` | Исходное воспроизведение и результат исправления |
| `sensitivity.md` | Какой дефект внесён, какой тест его обнаружил, какой итог после устранения |
| `fixtures.manifest.json` | Версии, происхождение, длины и SHA-256 образцов |
| `history.json` | Логический порядок событий, версии, исходы, proof и стадии, seed для воспроизведения |
| `resources.json` | Счётчики и байты до операции, после отказа, после очистки и после drain |
| `review.md` | Результат независимой проверки K1–K48, открытые условия и замечания |

Сохранять stdout и stderr результата каждой команды, `$LASTEXITCODE` сразу после неё. Нулевая выборка, только пропущенные тесты, ранний возврат из process test и ошибка окружения не считаются прохождением.

Для воспроизведения гонок использовать управляемое время, барьеры, существующие тестовые точки и [общий механизм отказов](../../../crates/hydracache/tests/support/fault_injector.rs). Записывать seed и фактическую последовательность доставки. Проверять поступление ACK, версию, applied index, роль и последовательность вызовов через логические сигналы.

Не включать в доказательства реальные ключи, значения, сертификаты, токены, адреса и идентификаторы оборудования. Для учебных байтов использовать синтетические значения. Для остальных данных достаточно digest, длины и типа.

### 15.2. Общие условия остановки

- Рабочее дерево сменило базу или параллельная правка затрагивает тот же участок. Сверить изменения и повторить исходную проверку.
- Требуется исправлять незавершённый тест другого этапа для получения зелёного результата.
- Возникло незарегистрированное изменение wire/durable формы.
- Новый метод может вернуть успех после неподтверждённого изменения, потерять срок или примениться повторно.
- Старый клиент получил новое сообщение, которое не может разобрать.
- Доказанный отказ был заменён отсутствием записи, несовпадением или успешным повтором.
- Превышен существующий предел ресурсов и для продолжения предлагается просто увеличить его.
- Для допуска новой операции пришлось снять ReadIndex, подтверждение резерва, проверку области, защиту существующего старого профиля или обязательные ворота выпуска.

Остановка относится к зависимому участку. Независимые проверки и работа в остальных согласованных файлах продолжаются.

## 16. Ближайшее задание исполнителям

### Developer

Начать с A после освобождения соответствующего серверного участка и сборочного окна.

1. Сверить `S/hc2.rs::dispatch_invocation_async`, `to_client_request`, `S/hc2_bulk.rs::normalize`, `X/local_backend.rs::handle_compare_and_set`.
2. Добавить воспроизведение `plan021_legacy_cas_ttl_rejected_before_apply` и `plan021_legacy_batch_cas_ttl_rejected_before_apply`. Сначала сохранить красный результат на прежнем коде.
3. Ввести общий явный отказ старого ненулевого CAS до преобразования и до исполнения первого элемента локального пакета.
4. Проверить `Unsupported/Never`, прежние байты, срок, счётчик мутаций, отсутствие новой записи и события.
5. Сохранить нулевой CAS и действующие распределённые проверки. Согласовать обработчик interop peer и примечание в COMPAT.
6. Выполнить команды A, представить отдельный diff и доказательства K1–K3, K44–K45. В этом изменении не начинать генерацию и выделение общего решения.

### Tester

Независимо проверить A на совпадающем и несовпадающем expected, с tenant isolation и без неё, в одиночном вызове и смешанном Batch.

Контрольный сценарий:

```text
t=1000    PUT(k, A, ttl=100)
t=1010    CAS(k, expected=A, replacement=B, ttl=500)
t=1010    GET(k), GetTtl(k), счётчик мутаций, события
t=1100    повторное чтение с управляемым временем
```

На исходном локальном коде ожидается ошибочная установка `B` без срока. После A в `t=1010` ожидаются `Unsupported/Never`, `A` и остаток 90 мс. В `t=1100` исходная запись истекает. Отказ не создаёт события.

Второй сценарий — пакет `[Put(other,X), CompareAndSet(k,A,B,500)]`. После отказа `other` отсутствует. Третий — тот же CAS с нулевым TTL, прежний успешный результат сохраняется.

Отдельно проверить чувствительность к удалению проверки, неверному коду ошибки и поздней проверке внутри пакетного цикла. Представить фактические наблюдения и решение по каждому критерию A.

### Reviewer и координатор

Проверить отсутствие посторонних правок, достаточность доказательств и соответствие предыдущим контрактам. После A разрешить B. После B зафиксировать формы раздела 4 перед C. После C разделить D, E и свободные части F. Принимать распределённую реализацию отдельно от права её включить.

**Для начала A дополнительных решений владельца не требуется.** Решения по D5, OD-2, производственному учёту квоты арендатора и расширению подтверждения PLAN-020 остаются отдельными границами допуска.


## 17. Правки после ревью

Этот раздел имеет приоритет над разделами 1–16. Основание — [ревью плана](../../testing/imap/0.75/od7-local-plan021/reviewer-plan.md) и статическая сверка рабочего дерева `24832bc80` с незавершёнными изменениями PLAN-020 B2. Сокращения путей — по §1.3. Сборки и тесты не запускались. Ниже указаны ожидаемые результаты.

### 17.1. A. Граница исправления старого CAS

**Заменяет** строки 32, 779, 803–809, 838 и уточняет §16. Объединить A1 и A2 в одну проверяемую правку сервера, interop peer, обоих SDK и COMPAT.

- Сервер отклоняет старый CAS при `ttl_ms != 0` с `Unsupported/Never` до исполнения одиночной операции или первого элемента Batch. Распределённые проверки сохранить. Основание — `S/hc2.rs:1094–1119,1254–1255,1313–1319`, `S/hc2_bulk.rs:189–210`.
- Оба SDK исправить **уже в A**. Исходный `Duration` доступен в `H/src/client.rs:366–387,578–607` и `J/internal/GrpcHydraCacheClient.java:259–268,345–370`. Ввести отдельную проверку старого CAS до преобразования срока и регистрации вызова. Любой положительный срок, включая 1 нс, даёт `Unsupported/Never` без отправки. Сохранить прежнюю проверку недопустимых длительностей. Общие `ttl_millis` и `ttlMillis` для PUT не менять.
- В COMPAT явно записать ограничение старых SDK. `H/src/types.rs:439–444` и `J/internal/GrpcHydraCacheClient.java:862–867` округляют 1 нс до нуля. Даже исправленный сервер получает обычный нулевой CAS, при успехе очищающий TTL. Различить эти случаи на сервере невозможно.
- В E3 четырёхаргументный `HydraMap.replace` с положительным целым числом миллисекунд переходит на `replace_if_value`. Дробный срок получает `invalid_argument` до отправки. Нулевой срок остаётся на старом CAS.

**Форма.** Protobuf, HC/1, поколения и публичные сигнатуры не меняются. Существующее поле `CompareAndSetRequest.ttl_ms = 4` сохраняется.

**Проверка A.** Дополнить §6.3.

| Тест | Ожидание |
|---|---|
| `plan021_legacy_cas_duration_rejected_before_send`, `LegacyCasTest.plan021RejectsPositiveDurationBeforeSend` | Rust и Java, обычный и recovering-клиент, одиночный CAS и Batch. Для 1 нс, 1 мс и 1 мс + 1 нс нет отправки, для нуля прежний результат |
| `plan021_legacy_rounded_zero_is_indistinguishable` | Старые байты после округления 1 нс совпадают с нулевым CAS. Успешная замена очищает TTL |
| `plan021_legacy_batch_cas_ttl_rejected_before_apply` | При ненулевом поле на проводе первый PUT смешанного пакета отсутствует, прежнее значение и срок сохранены, событий нет |

Начать с красного воспроизведения §16 на исходном dispatcher и SDK. После исправления повторить его с обходом клиентской проверки, отправляя исходный protobuf непосредственно серверу. Это сохраняет независимую проверку серверного отказа.

К командам §6.3 добавить:

```powershell
cargo +1.94.0 test --locked -p hydracache-client-hc2 --lib --tests -- plan021_legacy_
mvn -B -ntp -f sdks/java/pom.xml -pl hydracache-client-hc2 -am test
```

### 17.2. B1, C2, D2, E1–E2, F3. Идентичность первоначальной отправки

**Заменяет** строки 498, 670–696, 1117–1129, 1317, 1406–1407. Уточняет строки 1613 и 1646.

Одного совпадения ID и digest недостаточно. Локальная очистка удаляет запись целиком (`X/local_backend.rs:557–564`). Локальный `topology_epoch` всегда равен 1 (`S/hc2.rs:233–239`).

**Форма HC/2 поколения 7.** Добавить в `HandshakeAck`:

```proto
oneof map_replay_scope {
  bytes local_generation = 17;
  MapMarker member_scope = 18;
}
```

Поля свободны в `H/proto/hc2_contract.proto:71–80`. Для `MAP_RETAINED_OUTCOMES` выбранная область обязательна. Участник использует существующий `HandshakeAck.topology_epoch = 4`. При нулевой эпохе новую идентичность не выдавать.

**SDK.** Ввести неизменяемый `MapRetryHandle` с `cluster_id`, исходной областью, уникальным ID и снимком канонического запроса. Создавать до первой отправки, предоставлять вызывающему коду до возможной потери ответа. Для каждой самостоятельной идентифицированной мутации SDK создаёт новый 128-битный случайный nonce. Пользовательский ID сам по себе повторно использовать как идентичность вызова запрещено. Анонимные вызовы остаются анонимными.

`retry_map_mutation(handle, options)` и `retryMapMutation(handle, options)` используют только сохранённую идентичность и `retained_only=true`. Переподключение не заменяет исходную область текущей. Сохранять согласованную область при обработке ACK в `H/src/client.rs:232–259`, `J/internal/GrpcHydraCacheClient.java:163–187`.

**Локальный профиль.**

- `local_generation` — 16 случайных байт экземпляра backend и 8 байт номера окна допуска в big-endian. Новое создание backend и полный reset меняют идентификатор экземпляра. Номер окна монотонно растёт каждое 24-часовое окно. Длительность окна не превышает срок хранения исхода.
- Передавать `l7:<generation_hex>:<nonce_hex>` через существующий `RequestMeta.idempotency_key`. В HC/1 v5 использовать `ClientRequestEnvelope.idempotency_key`. Дополнительного поля `Mutate` не требуется.
- Под замком таблицы проверять область, полный ID и digest. Новую установку разрешать только в текущем поколении. При смене окна SDK обновляет рукопожатие перед новой отправкой. Исход предыдущего окна доступен до собственного срока истечения по полной первоначальной идентичности. Досрочное освобождение идентичности без смены поколения запрещено. При нехватке места отказать по §4.8.
- При отсутствии записи, чужом экземпляре или закрытом окне без сохранённого исхода вернуть `OutcomeUnknown`. Старый запрос не создаёт новую запись даже с `retained_only=false`. Очистка и смена поколения используют один источник времени без обратного хода. Учесть `X/local_backend.rs:88–105`, `X/lib.rs:70–73,414–418`.

**Распределённый профиль.** Использовать `w10e:<epoch>:<nonce>` с первоначальной эпохой ACK. Входной синтаксис уже проверяет `S/hc2.rs:1232–1245`. После проверки сформировать отдельный внутренний ключ `w10e:<epoch>:map7:<scope_digest_hex>` по образцу `S/hc2_bulk.rs:237–242`. Digest области включает проверенного клиента, арендатора, namespace, его поколение и исходный ID. Обе формы укладываются в 128 байт.

Владелец сначала ищет точный подтверждённый исход, затем проверяет допустимость новой установки. `S/imap_value_plane.rs:1131–1138,2244–2277` уже разделяет эти действия. Устаревший ID может получить доказанный прежний результат после смены владельца. Без доказательства вернуть `OutcomeUnknown`. Не принимать прежнюю эпоху для новой установки. Сохранить правила маркеров `S/imap_value_journal.rs:235–238,448–468,745–750`.

**Этапы.** B1 закрепляет правила и тестовые векторы. C2 фиксирует ACK и представление ID. D2 реализует локальную проверку, E1–E2 — handle, F3 — проверку владельцем.

| Тест | Ожидание |
|---|---|
| `plan021_retained_only_cannot_alias_reused_id` | Потерять ответ с `previous=A`, очистить окно, повторить пользовательский ID и операцию над `B`. Старый handle получает неизвестность, новый — `B` |
| `plan021_retained_only_rejects_restarted_instance` | После reset и перезапуска прежний handle не получает результата нового экземпляра даже при принудительном совпадении nonce |
| `plan021_issued_identity_survives_promotion_without_reexecution` | После promotion точный сертифицированный исход доступен, после удаления доказательства прежний ID не устанавливается повторно |

### 17.3. C2, D3, E1–E3, F5. Восстановление подписки

**Заменяет** строки 469–484, 740, 765–767, 1273, 1420, 1473, 1726.

Существующие `H/src/reconnect.rs:886–909` и `J/RecoveringHydraCacheClient.java:495–508` повторно регистрируют подписку после ремонта. `S/value_plane_subscription.rs:86–97` начинает наблюдение с текущего состояния. Для новой подписки такой порядок запрещён.

**Форма HC/2.** Добавить:

```proto
// MapSubscribe
bool repair_start = 8;

// MapSubscriptionAck
bytes repair_token = 5;

// ClientEnvelope.oneof message
MapRepair map_repair = 33;

message MapRepair {
  uint64 subscription_id = 1;
  bytes repair_token = 2;
}
```

Подтверждение `MapRepair` возвращать существующим `MapSubscriptionAck` с correlation ID команды. Старые `Subscribe`, `SubscriptionAck` и HC/1 не менять.

**Порядок восстановления.**

1. После gap закрыть обычную выдачу. `beginRepair()` регистрирует новый экземпляр подписки с прежним фильтром и `repair_start=true`. Старый экземпляр закрыть.
2. До ACK установить точку начала и включить накопление. Локально зарегистрировать receiver под защитой установки изменений. На участнике зафиксировать эпоху, владельцев, поколения и начальные версии всех партиций, затем читать историю строго после этих версий. `repair_token` однозначно связывает соединение, регистрацию и этот срез.
3. Только после ACK вызывающий код выполняет авторитетное чтение. `repair(token)` подтверждает завершение чтения. Проверить токен и непрерывность источника. Повторной регистрации нет.
4. После успешного ACK выдать накопленные события по порядку и продолжить живую доставку через ту же очередь. Запись, уже видимая восстановительному чтению, может присутствовать в накопленных событиях. Не удалять её по предположению о моменте чтения.
5. Предел накопления — до 1024 событий на подписку, совокупно до 16 МиБ на сервере с учётом ключей и значений, с соблюдением меньших действующих лимитов §4.8. При переполнении, потере истории, разрыве соединения или неподтверждённой смене владельца аннулировать токен, освободить очередь и выдать новый gap. Старый `repair` не открывает выдачу.

**Тип SDK.** `beginRepair() → RepairToken`, `repair(RepairToken)`. Числовой watermark остаётся показателем доставки. Для нового API одного watermark недостаточно.

| Тест | Ожидание |
|---|---|
| `plan021_repair_buffers_write_between_read_and_release` | Барьеры `gap → регистрация → чтение A → запись B → repair`. Клиент получает B либо новый gap |
| `plan021_repair_overflow_invalidates_token` | Превышение лимита событий или байтов даёт новый gap. Старый токен отклонён, квоты освобождены |
| `plan021_repair_rejects_previous_binding` | После переподключения или смены владельца без непрерывности поздний ACK и прежний токен не открывают выдачу |

C2 закрепляет протокол до генерации. D3 и F5 проверяют накопление на соответствующем backend. E проверяет оба SDK и фасад.

### 17.4. C1–C2, F1. Версии вызовов владельца

**Заменяет** строки 581, 954, 1576–1580, 1836.

Сейчас `ClientRequestEnvelope::new` выбирает максимальную версию (`P/lib.rs:579–587`). Его вызывают `S/hc2.rs:1205` и `S/hc2_bulk.rs:64`. Версию проверяют `S/imap_hc2_route.rs:456` и `S/imap_hc2_bulk_route.rs:350–355`.

| Маршрут | Внутренняя форма | Версия вложенного HC/1 |
|---|---|---|
| Прежняя одиночная операция | `OwnerCall.version=1` | Явно 4 |
| Прежний Batch | `OwnerBatchCall.batch_schema=1` | Явно 4 у каждого элемента |
| Новая одиночная операция | `OwnerCallV2.version=2` | Явно 5 |
| Новая пакетная операция | Отложена до W3 | Запрещена |

Выбирать версию явно при нормализации, до вычисления fingerprint. Старые структуры и `hash(&call)` сохранить побайтно.

Для новых операций добавить отдельные `OwnerCallV2`, `OwnerReplyV2`, вариант `ReplicaMessage::OwnerV2` и метод транспорта `call_owner_v2`. Основание — `S/imap_hc2_route.rs:44–63,545–577`, `S/imap_value_plane.rs:169–193`, `S/grid_host.rs:2573–2578,4494–4506`. Учитывать `serde(untagged)` и `deny_unknown_fields`. Новая форма обязана однозначно отличаться от v1.

V2 передаёт исходные principal, tenant, поколения участников, эпоху маршрута, партицию, срок, согласованный предел ответа, область повтора и конверт v5. Ответ содержит fingerprint полного вызова и определённость. Владелец повторно проверяет полномочия, профиль, назначение и срок. Допускается одна пересылка.

Использовать отдельное доказательство расширенного профиля для текущего поколения участника. Существующая проверка `S/imap_ops.rs:310–332`, `S/imap_value_rebalance.rs:160–180` различает поколения участников, но нынешняя версия профиля равна 2. Сохранить её для старых операций. Для нового пути требуется доказанный профиль 3.

Старый владелец или резерв исключает допуск новой операции. При известной несовместимости вернуть `Unsupported/Never` до отправки, при отсутствии доказательства готовности — `Unavailable/not_ready`. После неоднозначной отправки сохранить `OutcomeUnknown`. Понижение до v1 и выполнение на входном узле запрещены.

| Тест | Ожидание |
|---|---|
| `plan021_legacy_owner_and_batch_keep_v4_bytes` | Старый и новый узлы в обоих направлениях. Реальные байты одиночного вызова, пакета, вложенных конвертов и обоих fingerprint совпадают с образцами |
| `plan021_owner_v2_requires_proven_member_generation` | Новый владелец выполняет один вызов v2. Старый владелец, старый резерв и неподтверждённое новое поколение исключают установку |
| `plan021_owner_v2_cannot_enter_legacy_batch` | Вложенная новая операция в Batch или v1 отвергнута до исполнения |

### 17.5. До F3. Завершение анонимного pending

**Заменяет** строки 712–732, 1613–1620 и уточняет K33.

**Это действующая ошибка надёжности распределённого пути.** Отмена после локального flush и до предложения Raft может оставить всю партицию закрытой для других изменений в той же эпохе.

- `S/imap_value_plane.rs:1788–1825,1845–1865,1936–1952` допускает выход с установленным pending до предложения.
- `prepare:2288–2302` позволяет одинаковому анонимному PUT продолжить прежнюю мутацию при совпадении ключа, `None == None` и fingerprint.
- Для другой мутации `S/imap_value_journal.rs:767–779` возвращает `Busy`, который в `S/imap_value_plane.rs:2390` превращается в `before_apply()`. Освобождение writer и storage проблему не устраняет.
- PLAN-020 подтверждает уже сертифицированный эффект живого первоначального PUT. Незавершённая мутация без принятого сертификата исключена из этой гарантии (`PLAN-020.md:316,441`). Текущий `imap_put_confirmation_deadline_tests.rs:246–293` после отмены отправляет тот же `put(b"first")`. Проверки другого ключа там нет.

**Первый красный тест на нынешнем коде** — `plan021_cancelled_anonymous_put_does_not_block_other_key`. Использовать барьеры `CancelAt::Ack` и `CancelAt::ProposalStorage` из `S/imap_put_confirmation_deadline_tests.rs:134–170`. Отменить первый PUT, затем записать другой ключ той же партиции, не меняя эпоху. На исходном коде ожидается отказ второго PUT при свободных writer и storage.

**Решение F3a.** Выделить завершение прежней анонимной мутации в `ValueBackend::finish_anonymous_pending`. Запускать под writer партиции перед самостоятельным решением следующей записи, включая прежние операции.

1. Получить свежий ReadIndex. Если точный сертификат уже принят, использовать подтверждённое состояние.
2. Для неподтверждённого pending проверить неизменность эпохи, prior, назначения, поколений, состава резервов и допустимость перехода. Проверить точный локальный образ.
3. Завершать исключительно сохранённую `Mutation` с прежним сертификатом, значением, сроком и решением. Получить точные durable ACK всех обязательных резервов через существующий `ReplicaApply`. Не создавать вторую локальную версию и вторую дельту. Повтор одинаковой дельты уже распознаёт `S/imap_value_delta.rs:206–210`.
4. Под действующим `RaftValueWriteFence` предложить тот же префикс при сохранённом prior и дождаться его подтверждения. Учесть возможное запоздалое предложение. Доказать единственность эффекта. Основание — `S/imap_value_plane.rs:2123–2157`, `crates/hydracache-cluster-raft/src/read_index.rs:591–620`.
5. Получить свежий авторитетный срез и заново решить следующий запрос. Не передавать ему ответ завершённого вызова. Не продлевать клиентский deadline. При отмене завершения следующий писатель может продолжить тот же процесс.
6. При отсутствии доказательства сохранить pending и отказать в новом изменении. Не удалять pending по таймауту. Не перезаписывать его другой мутацией в той же эпохе. Не требовать искусственной смены эпохи для штатного восстановления при доступных копиях.

Существующий совместимый путь одинакового анонимного PUT и проверки PLAN-007–020 сохранить. Для новых операций совпадение двух отсутствующих ID никогда не разрешает выдачу прежнего ответа. `retained_only` не запускает завершение или установку.

**Форма.** Новых protobuf, HC/1, команд Raft и полей журнала нет. Отдельный внутренний результат завершения содержит подтверждённый префикс без пользовательского ответа.

| Тест | Ожидание |
|---|---|
| `plan021_cancelled_anonymous_put_does_not_block_other_key` | При восстановленной доступности второй ключ записан в той же эпохе. Первый эффект сертифицирован один раз |
| `plan021_pending_completion_survives_restart_and_late_proposal` | После открытия журналов и доставки позднего предложения сохранены один эффект, один сертификат версии и одна дельта |
| `plan021_two_anonymous_swaps_do_not_share_pending` | После `A → B` второй самостоятельный обмен на B возвращает B |
| `plan021_two_anonymous_insertions_have_one_winner` | Один подтверждённый `inserted`, следующий вызов получает `present` |
| `plan021_pending_completion_requires_all_exact_acks` | При неверном ACK, смене назначения или prior нет нового эффекта и ложного успеха |

F3a принять отдельно до F3b с новыми мутациями. Если завершение требует изменения правил Raft, формата журнала или ослабления проверок PLAN-020, остановить F3 и вынести отдельное решение по надёжности.

### 17.6. D3. Порядок локальных событий

**Заменяет** строку 1147 и уточняет строки 1092–1094.

Выбрать публикацию под тем же замком store, который защищает установку. Отдельную очередь переупорядочивания не вводить.

Старые CAS и PUT сейчас освобождают store перед `record_invalidation` (`X/local_backend.rs:447–470,598–636`). Перенести присвоение версии, снимок значения и неблокирующую публикацию в общую критическую секцию успешной установки. Применить правило ко всем изменяющим путям, включая удаление, TTL, пакетную запись и очистку, в обеих ветках tenant isolation.

`X/edge_state.rs:465–500` сейчас выдаёт `message_id` только при наличии получателей. Версию записи присваивать независимо от числа подписчиков. Регистрацию receiver согласовать с тем же замком после проверки арендатора. Под замком запрещены сетевое ожидание, пользовательский callback и повторный захват isolation. При переполнении действует §17.3.

**Форма.** Расширить внутренний `ClientSurfaceMutationEvent` по §9.3. Protobuf и HC/1 дополнительно не менять.

**Тест D3** — `plan021_legacy_and_extended_mutations_publish_in_commit_order`. Барьером остановить старый PUT или CAS после установки до публикации. Запустить новый `getAndPut` того же ключа. До снятия барьера новая установка не проходит. После снятия получены ровно версии 1 и 2 с соответствующими значениями, без дублей. Проверить обе ветки isolation и двух независимых клиентов.

### 17.7. C2. Один кодек postcard и граница W6

**Заменяет** строки 523, 951, 979. Дополняет §1.2.

Для v4 и v5 использовать общий postcard-кодек. В `P/lib.rs:1243–1268` обе версии направлять в существующие `postcard::to_allocvec` и `decode_postcard_exact`. Новые варианты добавлять только в конец enum. Не создавать `WireMessageV4`, `RequestV4`, `ResponseV4`.

Сохранить проверку минимальной версии до кодирования и после декодирования (`P/lib.rs:76,124–126,1220–1239`). Ветки v1–v3 и прежние индексы оставить без изменений. Явно согласовывать версию внешнего кадра и вложенного конверта.

**Тесты C2.** `plan021_v4_roundtrips_original_bytes` подтверждает прежние байты. `plan021_v5_operations_refuse_v1_to_v4` отвергает новые запросы и ответы при прямом кодировании и внутри поддельного старого кадра. `plan021_public_hc1_still_refuses_extended_map` сохраняет ограничение публичного HC/1.

**Отложенная часть W6.** Строки `V:570–572` остаются самостоятельным открытым требованием. Нужен версионированный контракт числа партиций, идентичности хеширования, эпохи топологии, авторитетного владельца, упорядоченных резервов, режима маршрутизации, уровня согласованности, применённой версии и структурированных рекомендаций при устаревшем владельце. `MapVersion` и приватный `OwnerCallV2` покрывают только часть требования.

В B1 зарегистрировать отложенный объём в матрице и реестре. Дополнительные публичные поля маршрутизации в C не вводить. Будущий тест `imap075_routing_contract_rejects_discovery_as_authority` должен доказать, что подсказки обнаружения узлов не дают полномочий владельца. До отдельной приёмки этого контракта W6 целиком не закрывать.

### 17.8. Порядок работ и ближайшее задание

**Заменяет** строки 1886–1887, 1891 и уточняет §16.

- A начинать после освобождения сборочного окна PLAN-020 B2. Общий файл A и PLAN-020 B3 — `docs/COMPAT.md` (`PLAN-020.md:302`). Интегрировать последовательно. Обязательного пересечения в `S/hc2.rs` нет.
- После A разрешить B1 параллельно PLAN-020 B3. Перечни файлов `PLAN-021.md:848–850` и `PLAN-020.md:279–302` непосредственно не пересекаются.
- До C согласовать §§17.2–17.4. C1 закрепляет COMPAT и исходные байты, C2 — формы, C3 — генерацию.
- После C разрешить параллельную подготовку D, E1 и E2. У сервера есть прямая зависимость от Rust SDK и его `wire` (`crates/hydracache-server/Cargo.toml:30`, `S/hc2.rs:10–22`). Изменения схемы объединяет исполнитель C, `T/hc2_map_local_075.rs` ведёт исполнитель D.
- F3a зависит от завершения пересекающихся правок PLAN-020 и согласования F1. F3b зависит от принятого F3a. Условия D5, OD-7 и OD-2 сохраняются. Одна сборка за раз.

**Developer.** Выполнить только объединённый A по §§6.1, 6.3, 16 и 17.1. Сначала сохранить красные результаты сервера и SDK. Затем исправить четыре серверных пути, interop peer и оба SDK, внести датированное уточнение COMPAT. Без генерации и изменений новых форм.

**Tester.** Независимо повторить сценарии §16 с нулём, 1 нс, 1 мс и 1 мс + 1 нс. Раздельно проверить исходный SDK, обновлённый SDK и прямую отправку protobuf. Для смешанного пакета проверить отсутствие первого PUT. Для отказа проверить значение, остаток TTL, счётчик мутаций, события и число отправок. Отдельно воспроизвести отрицательный контроль с проверкой внутри пакетного цикла.

**Доказательства.** В `D/od7-local-plan021/A/` сохранить состояние исходников, отдельный diff, `commands.md`, `before.log`, `after.log`, `sensitivity.md`, старые байты и таблицу результатов по K1–K3, K44–K45. Остановить A при изменении нулевого CAS или обычного PUT, частичном исполнении Batch, отправке положительного TTL обновлённым SDK либо исчезновении серверной проверки.
