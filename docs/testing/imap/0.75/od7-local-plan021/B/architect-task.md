# PLAN-021 — задание на этапы B и C1

**Решение координатору — начинать B1.** После него можно выполнять чистую функцию B2, адаптеры embedded и local, готовить независимый эталон B3. Серверный адаптер B2 передать исполнителю только после освобождения файлов PLAN-022 и фиксации принятой базы.

C1 требует отдельного исполнителя совместимости. Подготовку старых образцов можно начинать заранее на закреплённой ревизии. Изменения протокола, генерация и подключение новых операций остаются за C2 и последующими этапами.

Рабочий каталог — `hydracache-075-od7`, ветка `docs/0.75-od7-latency-budget`, проверенный HEAD — `0995aee43`.

Исследование выполнено только чтением. Файлы не изменял, сборки и тесты не запускал. Результаты существующих прогонов ниже взяты из сохранённых журналов.

## 1. Сверка плана с текущим кодом

Основание — [PLAN-021](docs/plans/0.75/PLAN-021.md), прежде всего §17, [RULES.md](docs/RULES.md), [COMPAT.md](docs/COMPAT.md) и [реестр готовности](docs/plans/V0_75_RELEASE_READINESS.md).

Для краткости использую следующие относительные пути.

| Обозначение | Каталог |
|---|---|
| `C/` | `crates/hydracache/src/` |
| `X/` | `crates/hydracache-client-transport-axum/src/` |
| `P/` | `crates/hydracache-client-protocol/` |
| `S/` | `crates/hydracache-server/src/` |
| `T/` | `crates/hydracache-server/tests/` |
| `I/` | `crates/hydracache-client-plane-spike/` |
| `M/` | `crates/hydracache-cluster-testkit/src/` |
| `Z/` | `crates/xtask/src/` |
| `D/` | `docs/testing/imap/0.75/` |

### 1.1. Что изменилось

| Файл | Подтверждённое состояние | Следствие для B |
|---|---|---|
| `S/imap_value_decision.rs` | Относительно базы плана `24832bc80` изменений нет. `WriteOp` содержит девять прежних вариантов. `decide` возвращает `Option<Decision>`, `Change` владеет `Vec<u8>` | Сохраняется подходящая точка подключения общего решения. Расширять `WriteOp` новыми сетевыми операциями в B не требуется |
| `S/imap_value_plane.rs` | `148f0eb57` добавил наблюдение маршрута, `PutRouteWatch`, `strict_reply`, `reused_pending`, подтверждение после изменения эпохи. PLAN-022 поверх HEAD меняет `write_inner` и `prepare` | Старые номера строк и схема single-pass `prepare` устарели. Не переносить изменения в этот файл параллельно |
| `S/hc2.rs` | `cf5906616` добавил `legacy_cas_has_ttl`, `local_operation_has_legacy_cas_ttl`, `legacy_cas_ttl_rejected`, защиту `to_client_request`, проверку арендатора перед локальным отказом | Потеря TTL исправлена. Сохранять отказ до исполнения первого элемента Batch и порядок авторизации |
| `S/hc2_bulk.rs` | Продуктовый `normalize` уже отклонял ненулевой TTL у CAS. Коммит A добавил регрессионный тест с включённым и выключенным источником времени | Повторная правка нормализации не нужна |
| `S/imap_value_journal.rs` | В ходе исследования в рабочем дереве появились `Mutation::matches_legacy_outcome` и `PartitionJournal::has_legacy_decision` | Это часть исправления PLAN-022. При интеграции B необходимо сохранить обе защиты |
| `S/imap_value_pending.rs` | Новый незакоммиченный модуль с `PreparedWrite::{Answer,Write,Finish}`, `retry_image`, `prepare_predecessor`, `finish_before_next_write`, `finish_anonymous_pending` | §17.5 уже реализуется отдельным исполнителем. Дублировать механизм в PLAN-021 нельзя |
| `S/imap_value_delta.rs`, `S/imap_value_repair_owner.rs` | PLAN-022 добавляет восстановление точной сертифицированной дельты и захват pending при переносе | C1 должен учитывать итоговые образцы после принятия этой работы |

### 1.2. Что в PLAN-021 устарело

1. **Этап A принят.** Продуктовый коммит `cf5906616`, фиксация приёмки `42f09e94a`. Основание — [отчёт этапа A](docs/testing/imap/0.75/od7-local-plan021/README.md).
2. PLAN-020 B2 завершён коммитом `148f0eb57`. Особое подтверждение разрешено только для анонимного одиночного PUT без TTL при выполнении всех прежних условий.
3. Описание потери ненулевого TTL локальным CAS в §2.1 теперь историческое.
4. Старое описание универсального совпадения анонимного pending заменяется механизмом PLAN-022. В текущем `retry_image` исключение для двух отсутствующих ID ограничено точным совместимым PUT без TTL.
5. Код §17.5 реализуется в [PLAN-022](docs/plans/0.75/PLAN-022.md). До F3b требуется принять его результат.
6. В §7.2 следующий номер версии показан неоднозначно. Сейчас `ValueBackend::prepare` уже вычисляет `prior.version.checked_add(1)` перед `WriteOp::decide`. Повторное увеличение запрещено.
7. Для postcard действует §17.7. Отдельные `WireMessageV4`, `RequestV4`, `ResponseV4` не нужны.
8. Для маршрута владельца действует §17.4. Старая одиночная операция и каждый элемент старого Batch должны оставаться на HC/1 v4 даже после увеличения `PROTOCOL_VERSION`.
9. Старое правило повторов §5.1 заменено §17.2. Совпадение пользовательского ID и digest само по себе недостаточно.

### 1.3. Состояние незавершённого PLAN-022

В [первом ревью](docs/testing/imap/0.75/od7-local-plan022/reviewer-code-1.md) описан ложный успех CAS через `StoredDecision::Legacy`.

За время исследования исполнитель добавил соответствующие тесты и проверки. В сохранённом [03-red.log](docs/testing/imap/0.75/od7-local-plan022/developer-2/03-red.log) зафиксированы **8 падений из 10 тестов**, включая фактический ответ `CasApplied { new_version: 4 }` вместо конфликта и две ошибки проверки deadline.

В прочитанном рабочем дереве уже присутствуют дополнительные проверки срока после решения и вычисления сертификата, а также ограничения Legacy. Последний доступный при сверке `04-focused.log` завершился ошибкой компиляции теста. Соответствующая строка уже менялась исполнителем.

**Исправление пока нельзя считать принятым.** Статус требуется обновить перед передачей серверного адаптера B2.

---

## 2. Задание developer — B1. Закрепить контракт

**Первый самостоятельный коммит. Продуктовые обработчики и протокол не менять.**

### Файлы

- `D/operation-contract.json`
- `D/surface-equivalence.json`
- `D/retry-idempotency.json`
- `D/resource-bounds.json`
- `D/mutation-stages.json`
- `D/test-registry.json`
- `D/release-w0-inventory.md`
- `docs/integrations/imap-compatibility-0.75.md`
- `Z/imap_contract.rs`
- `crates/xtask/tests/imap_contract_075.rs`

### Конкретные изменения

**1. Сохранить существующие 40 идентификаторов.**

| Метод | Канонический ID |
|---|---|
| `containsKey` | `contains_key` |
| `putIfAbsent` | `put_if_absent` |
| `getAndPut` | `get_and_put` |
| `getAndRemove`, `remove(key)` | `get_and_remove` |
| `replace(key,value)` | `replace_if_present` |
| `replaceIfValue` | `conditional_replace` |
| `setTtl` | `set_ttl` |
| `remainingTtl` | `remaining_ttl` |

Отдельные ID `remove`, `replace`, `ttl_changed` не вводить.

**2. Уточнить результаты и ошибки.**

Сейчас `operation-contract.json:171–182` содержит выбранные операции, но для нескольких методов указано ограничение `response_bytes` без соответствующего `response_too_large`.

Для каждого метода проверить согласованность:

- возвращаемых байтов, включая `previous`;
- ограничений запроса и ответа;
- ошибок размера, конфликта идентичности и исчерпания ресурсов;
- допустимых TTL;
- класса повтора;
- признака `expired_before_operation`, независимого от перехода.

Сохранить `set_ttl → replaced`, событие `Updated`.

**3. Разделить целевую поддержку и фактическую доступность.**

В `surface-equivalence.json` для HC/2 уже есть ячейки `enabled`, хотя сервер новых операций ещё не выполняет. В B1 добавить проверяемое различие между лабораторной моделью, целевым HC/2 поколения 7 и фактической доступностью.

Сохранить:

- `provisional`, `production_enabled=false`;
- публичный HC/1 — `unsupported_operation`;
- существующий RESP;
- Python без новых методов;
- member-профиль без включения новых возможностей.

При изменении структуры JSON синхронно обновить десериализацию в `Z/imap_contract.rs`. В ней используется `deny_unknown_fields`. Проверить потребителей `M/value_plane_capability_075.rs`, `Z/imap_capability_audit.rs`, не расширяя преждевременно `SDK_OPERATIONS`.

**4. Закрепить §17.2 и тестовые векторы идентичности.**

| Профиль | Идентичность |
|---|---|
| Local | `l7:<generation_hex>:<nonce_hex>` |
| Member, исходная | `w10e:<epoch>:<nonce>` |
| Member, внутренняя | `w10e:<epoch>:map7:<scope_digest_hex>` |

Локальное поколение содержит 16 случайных байт экземпляра и 8 байт номера окна в big-endian. Для каждого самостоятельного идентифицированного вызова SDK создаёт новый 128-битный nonce.

Векторы должны отличать изменение `expected`, значения, операции, ключа, клиента, арендатора, поколения namespace и TTL. Изменение correlation ID, маршрута или `retained_only` не должно менять идентичность первоначальной операции.

Сохранить классы `safe_read` и `same_identity_only_after_admission`. Зафиксировать восстановление подписки по §17.3 с регистрацией до восстановительного чтения и подтверждением через `repair_token`.

**5. Усилить валидатор.**

Изменить `validate_operations`, `validate_surfaces`, `validate_retry`, `validate_test_registry`. При расширении правил учесть `RETRY_RULES`, `MUTATION_RETRY_BOUNDARIES` и проверку источников `validate_registry_sources`.

Сейчас проверка классов повторов уже охватывает все 40 ID. Реестр тестов использует широкие префиксы, например `imap075::operation::`. Этого недостаточно для доказательства конкретной новой проекции.

Добавить тест `plan021_contract_rejects_missing_projection` с отдельными отрицательными вариантами:

- удалён обязательный результат;
- отсутствует `response_too_large` при соответствующем лимите;
- разрешён `put_if_absent(Preserve)`;
- изменён класс повтора;
- отсутствует конкретный тест;
- повторён ID;
- заявлено включение неподтверждённой возможности.

В B1 регистрировать существующие проверки контракта. Ссылки на будущие Rust-тесты добавлять одновременно с появлением их исходников, чтобы первый коммит оставался проверяемым.

Отложенную часть W6 зарегистрировать в матрице и реестре по §17.7. Полный контракт маршрутизации остаётся открытым.

---

## 3. Задание developer — B2. Чистое решение

### 3.1. Размещение и интерфейс

Создать `C/grid/map_mutation.rs`. Подключить через `C/grid/mod.rs` и выборочный `pub use` в `C/lib.rs`.

Текущий `grid` закрыт внутри `hydracache`, а transport, server и testkit уже зависят от этого crate. Дополнительная зависимость и новый crate не нужны.

Предлагаемый интерфейс следует §4.1 с явными вспомогательными типами состояния и ошибок.

```rust
pub enum MapEntry<'a> {
    Missing,
    Tombstone { version: u64 },
    Value {
        value: &'a [u8],
        version: u64,
        expires_at_ms: Option<u64>,
    },
}

pub struct MapTimeBounds {
    pub lower_ms: u64,
    pub upper_ms: u64,
}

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
    Inserted, Replaced, Removed, Present, Absent, Mismatch,
}

pub enum RemainingTtl {
    Absent,
    Eternal,
    ExpiresIn(Duration),
}

pub enum MapChange<'a> {
    Unchanged,
    Store {
        value: &'a [u8],
        expires_at_ms: Option<u64>,
    },
    Tombstone,
}
```

`MapMutationOutcome<'a>` должен содержать все поля §4.1:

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

Основная функция:

```rust
pub fn decide_map_mutation<'a>(
    entry: MapEntry<'a>,
    operation: MapMutation<'a>,
    time: Option<MapTimeBounds>,
    proposed_version: u64,
) -> Result<MapMutationOutcome<'a>, MapDecisionError>
```

`proposed_version` — уже рассчитанная следующая версия. За однократное проверяемое увеличение отвечает вызывающий код. Для старого embedded-счётчика сохранить действующие правила.

Отдельно выделить `classify_entry`, проверку условия, вычисление срока и проекцию чтения метаданных. `containsKey` и `remainingTtl` используют классификацию без формирования мутации.

Ошибки общего решения должны различать неверный TTL, отсутствие допустимого времени, неопределённость интервала и переполнение. Проекцию в прежние ошибки backend оставить адаптерам.

**Чистая функция не читает часы, не захватывает замки, не копирует значения, не меняет счётчики и не публикует события.** Она получает готовое наблюдение и возвращает описание эффекта.

### 3.2. Какие действующие вызовы переводить

| Место | Что использовать из общего решения | Что сохранить |
|---|---|---|
| `C/grid/conditional.rs::SingleKeyConditionalStore::compare_and_set` | Проверку отсутствия или точного совпадения | `require_linearizable_level`, `CasResult`, счётчик версии, обе метрики CAS |
| `put_if_absent` | Ветвь отсутствия через существующий CAS | Текущую делегацию |
| `replace_if_present` | Проверку присутствия | Отрицательный результат и однократное увеличение метрик |
| `remove_if_value` | Проверку точных байтов | `apply_tombstone`, прежнюю версию результата |
| `X/local_backend.rs::handle_compare_and_set` | Общую проверку `Exact` и `Present` | Обе ветки isolation, допуск tenant, `StoredValue::persistent` при успехе |
| `handle_remove_if_value` | Общее условие через embedded store | Синхронизацию lock service и текущую проекцию CAS |
| `handle_conditional_put` | Проверки `IfAbsent`, `IfPresentValue` | Проверку размеров, `admit_put_if_committed`, прежний `stored_value` |
| `X/lib.rs::apply_compare_and_set`, `sync_conditional_record`, `cas_response` | Использовать обновлённый embedded store | Порядок вызовов, ошибки и `CasMismatch.current` |
| `S/imap_value_decision.rs::WriteOp::decide` | Общую классификацию и условия `PutIf`, `Cas`, `RemoveIf` | Старые `Decision`, `Change`, `ClientResponse`, правила времени и установки |

Для прежних операций достаточно общих примитивов классификации и проверки условий. Принудительный перевод всех старых команд в шесть новых вариантов изменил бы отдельные контракты.

В частности:

- `WriteOp::request`, `fits`, `needs_current` сохраняют прежний набор и ограничения.
- У старых member PUT и DELETE `needs_current()` остаётся `false`.
- Старый DELETE продолжает создавать tombstone даже при отсутствии ключа.
- Старый CAS при успехе очищает TTL. При отказе HC/1 сохраняет `CasMismatch.current`, HC/2 возвращает прежний булев результат.
- `Change::with_ttl(_, Some(0), _)` у member сохраняет tombstone.
- Локальный `Expire(0)` сохраняет действующий путь установки срока, равного текущему времени.
- Старый `Persist` для уже бессрочной записи может возвращать `false`.
- Сохраняются три режима `CompareValueExpireMode` и проверка версии и срока в `ExpireDue`.
- `X/local_backend.rs::handle_put` без TTL и ID не получает дополнительного обращения к часам или выделения `previous`.
- `S/imap_value_plane.rs::prepare` желательно оставить без изменений. Действующий вызов `input.operation.decide(current.as_ref(), time, version)` уже предоставляет всё необходимое для адаптера.

Локальные `StoredValue` пока не содержат универсальной версии записи. Добавление версии и изменение порядка локальной публикации относятся к D1/D3.

---

## 4. Таблица решений для теста B2

Предлагаю оформить её в `crates/hydracache/tests/map_mutation_075.rs` как константные входные данные с заранее записанными ожидаемыми результатами.

### 4.1. Фиксированные входы

| Код | Исходное состояние |
|---|---|
| `M` | Ключ отсутствует |
| `T` | Tombstone версии 7 |
| `L` | Живое `V=A`, версия 7, бессрочно |
| `F` | Живое `V=A`, версия 7, абсолютный срок 1500 |
| `E` | Запись `A`, версия 7, срок 1000, доказанно истекла |
| `Z` | Живое пустое значение `Some([])`, версия 7 |
| `U` | Срок 1005 попал внутрь интервала неопределённости |

Время `[1000,1010]`, новая версия `8`, новое значение `N=B`.

Обозначения:

- `Ø` — `M`, `T`, `E`. Только для `E` выставляется `expired_before_operation=true`.
- `V` — любое из `L`, `F`, `Z`.
- `P` — `Preserve`, `∞` — `Eternal`, `A250` — `ExpireAfter(250ms)`.
- `D` — прежний абсолютный срок.
- `R(T)` — результат директивы. Для `P` сохраняется `D`, для `∞` срока нет, для `A250` новый срок равен `1260`.
- `—` в `previous` означает `None`. Пустые байты представляются `Some([])`.

### 4.2. Основная матрица

| До | Операция | Переход | applied | previous | После / TTL | Событие |
|---|---|---|---|---|---|---|
| `Ø` | `containsKey` | absent | чтение | — | false | — |
| `V` | `containsKey` | present | чтение | — | true, без передачи V | — |
| `Ø` | `remainingTtl` | absent | чтение | — | Absent | — |
| `L`, `Z` | `remainingTtl` | present | чтение | — | Eternal | — |
| `F` | `remainingTtl` | present | чтение | — | ExpiresIn(490) | — |
| `Ø` | `putIfAbsent(N,∞/A250)` | inserted | true | — | `N,R(T)` | Added |
| `V` | `putIfAbsent(N,∞/A250)` | present | false | V | `V,D` | — |
| Любое | `putIfAbsent(N,P)` | invalid_argument | false | — | Без изменения | — |
| `Ø` | `getAndPut(N,∞/A250)` | inserted | true | — | `N,R(T)` | Added |
| `Ø` | `getAndPut(N,P)` | invalid_argument | false | — | Без изменения | — |
| `V` | `getAndPut(N,P/∞/A250)` | replaced | true | V | `N,R(T)` | Updated |
| `Ø` | `getAndRemove()` | absent | false | — | Absent | — |
| `V` | `getAndRemove()` | removed | true | V | Tombstone / Absent | Removed |
| `Ø` | `replace(N,P/∞/A250)` | absent | false | — | Absent | — |
| `V` | `replace(N,P/∞/A250)` | replaced | true | V | `N,R(T)` | Updated |
| `Ø` | `replaceIfValue(X,N,T)` | absent | false | — | Absent | — |
| `V≠X` | `replaceIfValue(X,N,T)` | mismatch | false | — | `V,D` | — |
| `V=X` | `replaceIfValue(X,N,T)` | replaced | true | — | `N,R(T)` | Updated |
| `Ø` | `setTtl(∞/A250)` | absent | false | — | Absent | — |
| `V` | `setTtl(∞/A250)` | replaced | true | — | `V,R(T)` | Updated |
| Любое | `setTtl(P)` | invalid_argument | false | — | Без изменения | — |
| Живая запись | Успешная запись тех же байтов | replaced | true | По операции | Новая версия | Updated |
| Живая запись | Успешный `setTtl` с тем же сроком | replaced | true | — | Новая версия | Updated |
| Истёкшая версия | Действительный `ExpireDue` | удаление | true | — | Tombstone | Expired |
| Другая версия или срок | Старый `ExpireDue` | Без изменения | false | — | Без изменения | — |
| Любое | Доказанный повтор | Первоначальный | Первоначальный | Первоначальное | Текущее состояние неизменно | — |

Каждую объединённую строку раскрыть в самостоятельные случаи. Для `Z` проверять точное присутствие пустых байтов.

### 4.3. Версия и учёт

| Эффект | Версия записи | `entry_delta` | `value_bytes_delta` |
|---|---|---:|---:|
| Вставка | 8 | +1 | `len(N)` |
| Замена | 8 | 0 | `len(N) − len(V)` |
| Удаление | 8 | −1 | `−len(V)` |
| Изменение TTL | 8 | 0 | 0 |
| `present`, `mismatch` | 7 | 0 | 0 |
| `absent` | `None` допустим | 0 | 0 |
| Ошибка | Без изменения | 0 | 0 |

Рекомендую считать эти дельты относительно логически живого состояния. Если физически истёкшая запись ещё учитывается в квоте, адаптер должен снять её прежний расход ровно один раз. Проверять итоговые счётчики отдельно.

У отрицательного исхода с ID возможен `outcome_only`. В этом случае версия партиции может увеличиться, версия записи и данные остаются прежними.

### 4.4. Дополнительные обязательные строки

| Вход | Ожидание |
|---|---|
| `upper < deadline` | Запись жива, остаток `deadline − upper` |
| `lower < deadline <= upper` | Отказ, без изменения и события |
| `lower == deadline` | Доказанное истечение для мутации |
| Нет времени, запись бессрочная, директива Eternal | Допустимо |
| Нет времени, требуется оценить конечный срок | `not_ready` |
| `ExpireAfter(0)`, 1 нс, 1 мс + 1 нс | `invalid_argument` |
| `ExpireAfter(1ms)` | Допустимо |
| `315360000000ms` | Допустимо |
| `315360000001ms` | `invalid_argument` |
| Переполнение `upper + ttl` или номера версии | Отказ до установки |
| Два `replace(Preserve)` в разное время | Абсолютный срок неизменен |
| Запоздалый таймер после `replace(Preserve)` | Новая версия сохранена |
| Повтор после изменения значения и времени | Вернуть первоначальные байты, TTL и версию |

**Уточнение распределённого чтения.** Строки `Ø` для истёкшей записи относятся к доказанному логическому состоянию. Нынешний `JournalReadLane::read_live` отказывает при достижении срока до подтверждения tombstone. Этот барьер сохраняется. Простая проекция `lookup_ttl` для новых чтений недостаточна.

### 4.5. Значения по умолчанию

| Метод | По умолчанию |
|---|---|
| `putIfAbsent` | Eternal |
| `getAndPut` | Eternal |
| `replace(key,value)` | Preserve |
| Новый условный `replaceIfValue` | Явная директива |
| `setTtl` | Явная Eternal или ExpireAfter |
| Старый трёхаргументный `replace` и `Duration.ZERO` | Старый CAS, очищающий TTL |

Эти решения уже зафиксированы в [оценке архитектора](docs/testing/imap/0.75/od7-local-plan021/claude-evaluation.md). Повторного продуктового согласования для них не требуется.

---

## 5. B3 — независимый эталон

**Файл** — `crates/hydracache-cluster-testkit/tests/map_mutation_differential_075.rs`.

Использовать существующие модели для дополнительной сверки:

- `M/value_plane_model_075.rs::MutationOperation`, `apply_operation`;
- `M/value_plane_service_075.rs::dispatch`, `expiry`, `publish_at`;
- `M/value_plane_differential_075.rs`.

Обнаружены следующие расхождения.

| Место | Расхождение |
|---|---|
| `value_plane_model_075.rs:840–892` | `saturating_add` для времени и версии, `Preserve` способен дать `None` при вставке |
| `value_plane_model_075.rs:877–879` | DELETE отсутствующего ключа моделируется без эффекта, тогда как старый member DELETE создаёт tombstone |
| `value_plane_service_075.rs:1533–1545,1633–1638` | Условная замена может возвращать прежнее значение. Новый контракт §4.3 его не возвращает |
| `value_plane_service_075.rs:1592–1638` | Подтверждает ожидаемое поведение `setTtl → replaced + Updated` |

Поэтому первичным эталоном назначить самостоятельную таблицу из раздела 4 этого ответа и небольшую тестовую модель с собственными переходами, проверяемой арифметикой и журналом наблюдений.

**Запрещено** вычислять ожидаемый результат через `decide_map_mutation`, её вспомогательные функции или общую с продуктом реализацию расчёта TTL.

Минимальная смешанная последовательность:

```text
Missing
putIfAbsent(A, 500ms)       → inserted
putIfAbsent(B, Eternal)     → present(A)
replace(B, Preserve)        → replaced(A)
replaceIfValue(A,C,Eternal) → mismatch
setTtl(250ms)               → replaced
getAndPut([], Preserve)     → replaced(B)
getAndRemove()              → removed(Some([]))
getAndRemove()              → absent
```

Добавить последовательности с удалением по сроку, повтором, сменой версии, поздним таймером и одинаковыми байтами.

После каждого шага сравнивать значение, абсолютный срок, возвращаемый TTL, версии записи и партиции, переход, `previous`, дельты, события и определённость результата.

---

## 6. Legacy, повтор и стоимость сохранённого результата

### 6.1. Почему Legacy недостаточно

В `S/imap_value_journal.rs::Mutation::outcome_digest` вычисляется:

```rust
hash((&self.key, &self.identity, self.value()))
```

В digest отсутствуют операция, условие, TTL и первоначальный ответ. По историческому коду `42cde0f37` поддерживались безусловные PUT без TTL и Invalidate.

Опасное расписание из ревью:

1. Старый `PUT(k,X,i)` сохранён как Legacy.
2. Анонимный PUT устанавливает `Y` и прерывается.
3. Новый `CAS(k,Y,X,i)` завершает предшественника.
4. Результирующие байты совпадают с историческим digest.
5. Старый путь `InstallResult::Replay` способен вернуть заново рассчитанный успех без установки CAS.

### 6.2. Требование к developer

Сохранить исправление PLAN-022 в обеих точках:

- `PartitionJournal::has_legacy_decision` и проверка в `ValueBackend::prepare` для исключения неподдерживаемой операции;
- `Mutation::matches_legacy_outcome` внутри `install_with_batch` как дополнительная защита.

В B2 не вводить универсальное преобразование `InstallResult::Replay → текущий вычисленный ответ` для новых методов.

| Сохранённое состояние | Разрешённый результат |
|---|---|
| Legacy с доказуемо совместимым старым PUT без TTL или DELETE | Прежний совместимый повтор |
| Legacy с условной операцией, TTL или новой мутацией | `mutation_identity_conflict` |
| Legacy с нулевым digest-маркером | `outcome_unknown_dedup_expired` |
| Current без индивидуального сертификата | Сохранить прежнюю совместимость, не использовать как доказательство нового распределённого успеха |
| Certified с точным ID, digest и доказанным префиксом | Первоначальный полный результат |
| Pending с точным принятым сертификатом | Первоначальный полный результат |
| Неподтверждённый или отсутствующий результат при `retained_only` | Неопределённость, без новой установки |
| Тот же ID, другой digest | Терминальный конфликт |

Для новых анонимных операций совпадение двух отсутствующих ID не даёт права получить ответ предшественника. `retained_only` не запускает завершение pending.

**Обязательные регрессии** — сохранить `plan022_legacy_cas_after_predecessor_conflicts`, `plan022_legacy_cas_without_predecessor_conflicts`, проверки `IfAbsent`, `IfPresent`, обоих условных удалений и `plan022_legacy_unconditional_replays`.

В F добавить аналогичные проверки для всех шести новых мутаций, включая положительные и отрицательные исходы.

### 6.3. Где хранить прежние байты

Использовать существующую цепочку хранения:

```text
Mutation.decision
  → CachedDecision {
      request: digest,
      response: ClientResponse::MapMutation {
          outcome: MapMutationResult {
              transition,
              applied,
              previous: Option<Vec<u8>>,
              expired_before_operation,
              version,
              ttl
          }
      }
    }
  → StoredDecision::Certified { decision, prefix }
```

Локально расширить существующую `LocalClientDataBackend::idempotency_keys` полным результатом и его стоимостью. Сейчас там хранится только срок действия ID.

Существенные ограничения:

- `getAndPut(A→B)` сохраняет `A`.
- `getAndRemove(A)` сохраняет `A`, хотя новая строка становится tombstone.
- `Some([])` сохраняется отдельно от `None`.
- `putIfAbsent` при существующем ключе и `replace(key,value)` также требуют хранения `previous`.
- `Mutation.previous` уже обозначает digest предыдущего префикса партиции. Использовать это поле для прежнего значения нельзя.
- `ReplicatedValueRecord` и отдельный журнал результатов не расширять ради `previous`.
- В события прежнее значение не отправлять.

B определяет эту семантику. Реализация сохраняемой формы относится к D2 и F4.

### 6.4. Цена по памяти и журналу

Пусть `P` — длина прежнего значения, `N` — нового.

| Ресурс | Дополнительная стоимость |
|---|---|
| Чистое решение B2 | Заимствованная ссылка, без копии `P` |
| Один сохранённый результат | Как минимум `P` байт полезной памяти плюс метаданные и ёмкость выделения |
| `getAndPut` в pending | Одновременно прежнее значение `P` и новая запись `N` |
| `getAndRemove` в pending | `P` плюс tombstone |
| Материализованный журнал | `P` остаётся в metadata исхода до вытеснения |
| Репликация и перенос | Прежнее значение входит в сериализацию решения на каждой обязательной копии и в соответствующую дельту |

Существующая сериализация журнала использует `serde_json`. Если `previous` сохраняется обычным `Vec<u8>`, массив из `P` одинаковых байтов `0xff` занимает `4P + 1` байт JSON при `P > 0`.

| Пример | Расчёт |
|---|---:|
| Один `previous` размером 128 КиБ | 131 072 байта полезных данных |
| Его JSON из `0xff` | 524 289 байт |
| Два массива по 128 КиБ | 1 048 578 байт до остальных полей |
| 128 прежних значений по 128 КиБ | 16 МиБ полезных данных на партицию |
| 128 таких значений при худшем JSON | Более 64 МиБ |

При лимите metadata снимка 4 МиБ уже восемь максимальных массивов из `0xff` не помещаются даже без остальных полей. Поэтому предел 128 исходов нельзя трактовать как гарантию сохранения 128 максимально больших ответов.

Проверки, которые понадобятся в D/F:

| Место | Что проверять |
|---|---|
| `S/imap_value_view.rs::response_bytes`, `charge` | `Vec::capacity`, размер `StoredDecision`, вложенные выделения, pending, сырые JSON-байты |
| `PartitionJournal::projected_snapshot_meta_bytes` | Полный будущий сериализованный результат с учётом вытеснения |
| `ValueJournal::install_with_batch` | Фактическую metadata с pending, действующий предел 4 МиБ + 1 МиБ |
| `S/imap_value_snapshot.rs::admit_snapshot_growth` | Metadata 4 МиБ, строку 1 МиБ, снимок 256 МиБ |
| `S/imap_value_delta.rs::append_delta` | 128 дельт и 4 МиБ кодированных данных |
| `S/imap_value_repair_owner.rs` | Финальный участок 8 записей и 512 КиБ |
| `S/grid_host.rs::send_value_message` | Реальный JSON с Base64 внутри HTTP-конверта 2 МиБ |
| HC/2 | Полный `ServerEnvelope`, согласованный предел и потолок 8 МиБ |

Локальный целевой бюджет исходов — 32 МиБ, 4096 записей, 24 часа. При заполненной таблице это в среднем 8 КиБ на запись до накладных расходов. Сейчас ограничение локальных исходов по байтам ещё не реализовано.

Все размеры выше — расчёт по существующим форматам и ограничениям. Фактический RSS, стоимость дополнительных `clone`, физический объём sled и задержка не измерялись.

---

## 7. Задание developer — C1. Старые байты и COMPAT

**Зависимость — приняты B1–B3 и согласованы §§17.2–17.4.** До фиксации образцов не изменять `.proto`, перечисления postcard, сохраняемые структуры, правила сериализации и генераторы.

### 7.1. Что уже существует

| Путь | Содержимое |
|---|---|
| `I/tests/fixtures/hc2_generations_5_6.tsv` | Семь пар образцов поколений 5/6 |
| `I/tests/generation_compatibility.rs` | Проверка семантики старых сообщений |
| `I/tests/contract_schema.rs` | Проверки дескрипторов и старого handshake |
| `P/tests/fixtures/client-v1/handshake.hex` | Единственный найденный сохранённый HC/1-кадр |
| `P/tests/fixtures.rs` | Round-trip сохранённого кадра v1 |
| `P/tests/versioned_codec.rs` | Каталоги сообщений и проверки v1–v3 |
| `S/hc2.rs:1817–1818` | Константы прежних успешного и отрицательного `InvocationResponse` |
| `D/canonical-key-vectors.json` | Предварительные межъязыковые векторы ключей |
| `docs/testing/hc2-compat/` | Архивные клиенты, серверы и манифест совместимости |

Проверенные длины существующих HC/2-векторов:

| Вектор | 5, байт | 6, байт |
|---|---:|---:|
| handshake | 28 | 28 |
| ack | 31 | 35 |
| request | 53 | 53 |
| response | 20 | 20 |
| error | 24 | 24 |
| event | 20 | 20 |
| session | 21 | 21 |

`request` здесь представляет PUT, `response` — MutationResult, `session` — SessionHeartbeat. Существующий набор не покрывает все старые сообщения.

Каталоги `golden/5`, `golden/6` и `T/fixtures/plan021/legacy` при сверке отсутствовали.

### 7.2. Что снять до изменения форматов

| Целевой каталог | Обязательные образцы |
|---|---|
| `P/tests/fixtures/client-v1/` | Handshake, старые запросы и ответы, ошибка, invalidation, heartbeat |
| `P/tests/fixtures/client-v2/` | Предыдущий каталог плюс CAS, RemoveIfValue, блокировки, подписка, `CasApplied`, `CasMismatch` с отсутствующим и пустым значением |
| `P/tests/fixtures/client-v3/` | PUT с TTL, Expire, Persist, GetTtl, три состояния TTL, прежние ответы |
| `P/tests/fixtures/client-v4/` | Все действующие варианты, особенно ConditionalPut, CompareValueAndInvalidate, CompareValueAndExpire и его режимы |
| `I/tests/fixtures/golden/5/`, `golden/6/` | Полные ClientEnvelope и ServerEnvelope для старых операций, ошибок, Batch, подписок, gap, сессий, блокировок и отмены в поддерживаемом поколении |
| `T/fixtures/plan021/legacy/owner/` | `OwnerCall` v1, `OwnerReply`, `OwnerBatchCall` schema 1, `OwnerBatchReply`, вложенные конверты v4 и оба fingerprint |
| `T/fixtures/plan021/legacy/journal/` | Scope 1, Legacy-строки и `JournalRecordV2`, metadata, таймеры, pending, исходы всех старых форм |
| `T/fixtures/plan021/legacy/replica/` | `Mutation` v1/v2, ReplicaApply и ACK, сертификаты и их digest |
| `T/fixtures/plan021/legacy/events/` | `ArchivedEvent`, отдельное значение, удаление, `event=None` для outcome_only, EventPoll/EventPage |
| `T/fixtures/plan021/legacy/repair/` | Канонический снимок, корень, manifest, chunk, receipt, подтверждённая дельта, Seal, маркер незаконченной установки |
| `T/fixtures/plan021/legacy/keys/` | Физический ключ Java, HC/2 hex, канонический кадр, хеш и назначенная партиция |

Для HC/2 CAS отдельно закрепить:

- нулевой TTL с успехом;
- нулевой TTL с несовпадением;
- ненулевой TTL и зарегистрированный после A отказ `Unsupported/Never`;
- смешанный Batch с PUT перед запрещённым CAS;
- обычный PUT с конечным TTL.

Существующие эталоны `InvocationResponse` из этапа A:

```text
applied=true   0a0410012001b206020801
applied=false  0a0410012001b20600
```

Это внутренние ответы. Для C1 дополнительно нужны полные внешние конверты.

### 7.3. Особое внимание журналу

Для настоящих исторических форм использовать старые писатели.

| Ревизия | Назначение |
|---|---|
| `42cde0f37` | Исторические безусловные PUT/DELETE, Legacy digest |
| `a1391f0e5` | `StoredDecision::Current`, первое поколение условных решений и строк V2 |
| `ff7ac36e1` | Материализация `StoredDecision::Certified` |
| Принятый общий HEAD после PLAN-022 и B | Текущие действующие старые формы перед C2 |

Сверил существование этих исторических ветвей сериализации через Git. Самих образцов не создавал.

В `S/imap_value_journal.rs` сохранять точные данные по ключам:

- `scope` — сериализованный `(1u16, tenant, namespace, generation)`;
- `m` — metadata партиции;
- `v` — строка значения, включая tombstone;
- `e` — `ExpiryCandidate`;
- `h` — архив события, включая отдельный ключ значения;
- `w` — учёт размера строк снимка;
- `y` и `z` — блоки переноса и дельты.

Обязательно покрыть:

1. Legacy с действующим digest и нулевым маркером вытеснения.
2. Current без индивидуального сертификата.
3. Certified с точным `PartitionValuePrefix`.
4. Pending до и после принятия его сертификата.
5. Отрицательный `outcome_only` с ID.
6. Старое `CasMismatch.current` в состояниях `None`, `Some([])`, `Some(nonempty)`.
7. Значение с TTL, бессрочное значение и tombstone.
8. Снимок, построенный с подтверждённым, ещё не материализованным pending.
9. Дельту при обычной записи и восстановлении завершённого предшественника.

Точки опоры — `legacy_rows_are_eternal_and_future_or_modified_deadlines_fail_closed`, `imap_value_snapshot.rs::legacy_json_image`, `assert_large_snapshot`, `live_delta_receipt_is_ordered_idempotent_and_seals_only_the_caught_up_prefix`.

Для закрытых серверных типов использовать тестовый модуль внутри соответствующего crate. Не делать приватные структуры публичными ради экспорта образцов.

### 7.4. Архивы прежних клиентов

В [README архива HC/2](docs/testing/hc2-compat/README.md) зафиксированы:

- клиентская база `d1d1d44`;
- daemon поколения 5 — `539d74e7b`;
- daemon поколения 6 — `00508c688`.

Сохранить неизменный [манифест 0.68](docs/testing/hc2-compat/v0.68-preview.1.json).

До C2 дополнительно закрепить реальные клиентские пакеты поколения 6 с происхождением и контрольными суммами. Новый SDK с настройкой поколения 6 не заменяет архив старого клиента.

### 7.5. Манифест

В `D/od7-local-plan021/C1/fixtures.manifest.json` для каждого образца сохранить:

- относительный путь;
- формат, версию и направление;
- полный commit и tree исходного писателя;
- при необходимости хеш тестового экспортёра;
- исходную команду и имя теста;
- длину и SHA-256 фактических байтов;
- ожидаемый результат декодирования;
- отдельно fingerprint, сертификат или корень снимка, если применимо.

Для `.hex` и `.tsv` различать хеш файла и хеш декодированного массива байтов. В текущем рабочем дереве встречаются и LF, и CRLF.

Старые образцы впоследствии не перегенерировать обновлёнными кодеками.

---

## 8. Какие строки добавить в COMPAT

В `docs/COMPAT.md` уже зарегистрированы внешний клиентский протокол 4, HC/2 generation 6 / manifest 1, staged W10d format 2, ограничения снимков и исправление CAS этапа A.

В C1 добавить датированный раздел предложенных форм PLAN-021.

| Артефакт | Действующая форма | Назначение PLAN-021 |
|---|---|---|
| HC/1 | 1–4 | 1–5, общий postcard v4/v5, новые варианты только v5 |
| HC/2 | 5–6 | 5–7, новые методы только при generation 7 и принятой capability |
| Физический и канонический ключ карты | Предварительная форма | `CANONICAL_MAP_KEY_FORMAT_VERSION=1`, прежние байты и назначение партиции |
| OwnerCall/Reply | 1 | Сохранить v1 с вложенным HC/1 v4, новые `OwnerCallV2/OwnerReplyV2` с v5 |
| OwnerBatchCall/Reply | Schema 1 | Сохранить schema 1 и v4 каждого элемента. Новых пакетных операций нет |
| Mutation, ReplicaApply, ACK | 1/2 | 3 для расширенного исхода и подтверждённого вида события |
| Scope приватного журнала | 1 | 2 при явном переходе |
| JournalRecord | Legacy и V2 | Сохранить обе формы, `JournalRecordV2.format=2` |
| Metadata и StoredDecision | Legacy, Current, Certified | Версионированный расширенный профиль с полным результатом и previous |
| ArchivedEvent | Существующий JSON | Новая отличимая форма с видом события, идентичностью и digest |
| EventPoll/EventPage | `EVENT_SCHEMA=1` | 2 для новых фильтров и метаданных |
| Проверка участников | `VALUE_WIRE_GENERATION=2` | 3 для расширенного закрытого профиля |
| Снимок, manifest, перенос и дельты | Текущий канонический JSON и корень | Отдельный версионированный профиль расширенных metadata и передачи |

Для форм, которым план ещё не назначил конкретный номер, согласовать его до C2/F4. Не выдавать предложенный номер за действующий.

### Обязательные дополнения §17

- HC/2 capabilities `17–28`, операции и результаты `120–122`.
- `Handshake.max_response_bytes=16`, `HandshakeAck.max_response_bytes=16`.
- `HandshakeAck.local_generation=17`, `member_scope=18`.
- `ResponseMeta.map_certainty=16`.
- `ClientEnvelope.map_subscribe=32`, `map_repair=33`.
- `ServerEnvelope.map_event=32`, `map_subscribed=33`.
- `MapSubscribe.repair_start=8`, `MapSubscriptionAck.repair_token=5`.
- Сохранить `Capability 16` и `RequestMeta 16–18` свободными для отдельного решения K7.

У текущих `ClientRequest` и `ClientResponse` соответственно 21 и 17 вариантов. Предложенные новые индексы postcard `21–23` и `17–19` соответствуют добавлению в конец. Закрепить это тестом до изменения перечислений.

Сейчас `ClientRequestEnvelope::new` использует максимальную версию. В `S/hc2.rs:1215` и `S/hc2_bulk.rs:64` это станет причиной изменения старых fingerprint при переходе на v5. В C2 выбирать v4 явно до хеширования. Существующий `validate_protocol()` проверяет допустимость версии операции и сам по себе не закрепляет требуемую пару версий маршрута.

Для каждой строки COMPAT указать писателя, читателя, поддерживаемые версии, отказ неизвестной формы, порядок обновления и границу отката.

Переход приватного журнала выполнять после резервной копии и исключения старых писателей. Старый `open` не должен осуществлять автоматическую миграцию. После публикации нового scope старый бинарный файл обязан отказать до обслуживания.

---

## 9. Сравнение с другими системами

Проверил локальные исходники соседних проектов на ревизиях из [release-prior-art.md, §8](docs/testing/imap/0.75/release-prior-art.md#sources), а также соответствующие разделы PLAN-021 и официальную документацию.

| Система | TTL и условие | События и повтор |
|---|---|---|
| **HydraCache, целевой контракт** | `replace` сохраняет абсолютный срок, `getAndPut` по умолчанию очищает. Неуспешное условие не меняет срок | Успех создаёт одно событие. Подтверждённый повтор возвращает первоначальный результат без нового события |
| **Hazelcast IMap** | Успешный условный replace способен сдвинуть срок. Неуспешный сохраняет прежний. Аналог обмена — возвращающий старое значение `put`, который без TTL использует настройки карты | `PutIfAbsent` публикует изменение и выполняет backup только при успехе. Обычные map-записи отмечены как неповторяемые |
| **Redis** | `SET ... GET` возвращает прежнее значение. `NX`, `XX`, `IFEQ` задают условия. Без явного TTL успешный SET очищает прежний срок, `KEEPTTL` сохраняет | Изменение может дать `set` и отдельное `expire`. Стандартный SET не предоставляет сохранённого исхода по ID |
| **TiKV Raw CAS** | Сравнивает прочитанные байты и выполняет изменение в одном решении, TTL берётся из запроса | Возвращает предыдущие байты и флаг успеха, включая несовпадение. У HydraCache новый условный replace прежнее значение не раскрывает |
| **ScyllaDB** | `expiry <= now` означает истечение, учитывается tombstone | Подтверждает выбор граничного условия. Источник времени HydraCache остаётся собственным |
| **TigerBeetle** | Применим как образец обработки повторов | Сессия, номер запроса и checksum позволяют повторно выдать последний подтверждённый ответ |
| **NATS JetStream** | Применим как образец ограниченного окна | Дедупликация по ID сообщения, стандартное окно две минуты. После окна прежний ID может снова пройти |

### Проверенные источники

- Hazelcast `880efabcd8` — `../hazelcast/hazelcast/src/test/java/com/hazelcast/map/ExpirationTimeTest.java:136–168,525–550`. Отдельные тесты обычной записи и успешного/неуспешного условного replace.
- Hazelcast — `map/impl/recordstore/DefaultRecordStore.java:1230–1241`, `recordstore/expiry/ExpirySystemImpl.java:162–175`, `operation/BasePutOperation.java:84–94`, `PutIfAbsentOperation.java:51–70`, `ReplaceOperation.java:49–72`. Общая семантика времени описана в [IMap API](https://docs.hazelcast.org/docs/latest/javadoc/com/hazelcast/map/IMap.html).
- Hazelcast — `client/impl/protocol/codec/MapPutCodec.java`, `MapPutIfAbsentCodec.java`, `MapReplaceCodec.java`, `MapReplaceIfSameCodec.java`, `MapRemoveCodec.java`. Все проверенные записи используют `setRetryable(false)`.
- Redis `57a00274b` — `../redis/src/t_string.c:87–209,557–575`, [SET](https://redis.io/docs/latest/commands/set/) и [уведомления о ключах](https://redis.io/docs/latest/develop/pubsub/keyspace-notifications/).
- TiKV `bf73df27b` — `../tikv/src/storage/txn/commands/compare_and_swap.rs:83–152`.
- ScyllaDB `cd79b99112` — `../scylladb/mutation/atomic_cell.hh:218–225,262–263`.
- TigerBeetle `a3aa9f8ce` — `../tigerbeetle/src/vsr/replica.zig:6497–6576`.
- NATS `8e3793e3d` — `../nats-server/server/stream.go:1872–1873,5522,6932,7186`.
- Дополнительно Olric `792bb41fc`, приведённый в §3 PLAN-021 — `../olric/internal/dmap/atomic.go:112–137`, `put.go:257–289`. Обмен защищён общей блокировкой, при NX проверяется истечение.

**Вывод.** Предложенную таблицу HydraCache сохранять. Особо документировать отличие абсолютного `Preserve` от сдвига срока Hazelcast, явное `Updated` для `setTtl` и более сильную гарантию подтверждённого повтора.

В `SetTtlOperation.java` Hazelcast я подтвердил публикацию WAN-обновления и инвалидирование near cache. Полную цепочку обычного пользовательского EntryListener для этого вызова не проверял. Не проверял также повторы TiKV на уровне всего клиентского протокола, поведение сторонних систем при сбоях и их производительность. Соседние проекты не запускал.

---

## 10. Параллельная работа с PLAN-024

Учитывать последние решения в конце [PLAN-024](docs/plans/0.75/PLAN-024.md) и [PLAN-024-A3-INTEGRITY](docs/plans/0.75/PLAN-024-A3-INTEGRITY.md). Они уточняют первоначальный порядок.

| Работа PLAN-021 | Параллельно | Ограничение |
|---|---|---|
| B1 — JSON, матрица, контрактный валидатор | Да | Согласовать общие документы реестра, если их одновременно обновляют |
| B2 — новый `C/grid/map_mutation.rs`, подключение и тесты | Да | Не затрагивать существующий fault injector |
| B2 — `C/grid/conditional.rs` | Да | Сохранить прежние тесты и семантику |
| B2 — `X/local_backend.rs`, `X/lib.rs` | Да | PLAN-024 A этих файлов не требует |
| B2 — `S/imap_value_decision.rs` | Только после передачи PLAN-022 | Формально PLAN-024 A1/A2 не требует этот файл, но сейчас весь `imap_value_*` занят другим исполнителем |
| B2 — `S/imap_value_plane.rs`, journal, delta, repair | Нет | Прямое пересечение с PLAN-022 и PLAN-024 A/F |
| B3 — новый самостоятельный тест | Да | Не менять общую модель и oracle одновременно с PLAN-024 G |
| B3 — существующие файлы testkit | По согласованию | Возможное пересечение с моделью истории и квалификацией PLAN-024 |
| C1 — старые HC/1 и HC/2 образцы | Да, на закреплённой базе | Не принимать незавершённую серверную сборку за эталон |
| C1 — серверные образцы и COMPAT | Последовательно | Общие форматы PLAN-024 A3 и COMPAT также пересекаются с PLAN-025 |

**Особый конфликт с A3.** В [ревью целостности](docs/testing/imap/0.75/od7-local-plan024/reviewer-integrity.md#L220-L237) предложена сверка предыдущей версии ключа резервом.

Для этой проверки потребуется различать:

```text
NotRequired
Missing
Version(u64)
```

Версию брать из исходного `StoredEntry` до логической фильтрации TTL, включая tombstone. Резерв не должен заново определять истечение по своим более поздним часам.

Рекомендую объединить это изменение с будущей `Mutation` v3 после решения владельца. В B сохранить доступность исходной версии во входном состоянии. Дополнительное чтение резерва и изменение формата в B запрещены.

Параллельное редактирование независимых файлов не означает параллельных сборок. Сохраняется одно сборочное окно.

---

## 11. Готовое задание tester

### 11.1. Базовая проверка

До B2 зафиксировать два состояния:

1. Принятый A с неизменёнными исходниками старых тестов.
2. Согласованный интеграционный HEAD после принятия PLAN-022 для серверного сравнения.

Не смешивать показатели незавершённого PLAN-022 с регрессиями B.

По текущему отчёту A подтверждены старые байты, нулевой CAS, обычный PUT, политика арендатора, отказ смешанного Batch и отказ SDK до отправки. [Тестировщик A](docs/testing/imap/0.75/od7-local-plan021/A/tester-1.md) зафиксировал 39 успешных выполнений. Живой chrony не проверялся.

### 11.2. Новые тесты

| Тест | Обязательная проверка |
|---|---|
| `plan021_transition_table_is_complete` | Все раскрытые строки матрицы |
| `plan021_preserve_keeps_absolute_deadline` | Два успешных replace при разном времени |
| `plan021_preserve_cannot_insert` | Запрещённая вставка |
| `plan021_expiry_bounds_and_overflow_fail_closed` | Обе границы, отсутствие часов, длительности и переполнение |
| `plan021_set_ttl_is_replaced_and_updated` | Новая версия, прежние байты, одно событие |
| `plan021_previous_presence_is_not_length` | `None` отличается от `Some([])` |
| `plan021_sequences_match_independent_model` | Сравнение после каждого шага |
| `plan021_contract_rejects_missing_projection` | Отрицательные варианты машинного контракта |
| `plan021_legacy_owner_and_batch_keep_v4_bytes` | Реальные вложенные v4 и оба fingerprint |
| `plan021_v4_roundtrips_original_bytes` | Побайтовая совместимость старых кадров |

Для C1 дополнительно предусмотреть `plan021_legacy_journal_vectors_roundtrip` и `plan021_legacy_snapshot_and_delta_vectors_roundtrip`.

### 11.3. Проверка чувствительности

В отдельной проверочной копии последовательно внести и убрать каждое искажение.

| Искажение | Ожидаемое обнаружение |
|---|---|
| Preserve заменён на Eternal | Тест неизменности абсолютного срока |
| Preserve пересчитывает исходную длительность от нового времени | Второй replace |
| `lower >= deadline` заменено на `>` | Граничное истечение |
| `None` приравнено к пустым байтам | Проверка присутствия |
| Удалено событие setTtl | Проверка `Updated` |
| Условный replace возвращает прежние байты | Таблица проекций |
| Старые PUT/DELETE начинают читать прежнюю строку | Контроль числа чтений |
| Legacy допускает условный Replay | Регрессии PLAN-022 |
| Переставлены варианты postcard | Старые байты v4 |
| Старый OwnerCall получил v5 | Fingerprint одиночного вызова и Batch |

Каждое искажение должно обнаруживаться конкретным тестом. Сохранить отрицательный результат и повторный положительный после восстановления.

### 11.4. Команды для последующего исполнения

Команды ниже подготовлены для developer и tester. В рамках данного исследования они не выполнялись.

**B1**

```powershell
cargo +1.94.0 test --locked -p xtask --test imap_contract_075
cargo +1.94.0 xtask imap-contract-check --release 0.75
cargo +1.94.0 xtask imap-capability-audit --release 0.75
cargo +1.94.0 xtask doc-check
```

**B2, старые проверки до и после адаптеров**

```powershell
cargo +1.94.0 test --locked -p hydracache --test conditional_writes --test conditional_tombstone --test tombstone_replication -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-client-transport-axum --lib --tests -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test imap_dispatch_characterization_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- imap_value_plane:: imap_value_journal:: hc2:: --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace -- plan020_ plan021_ plan022_ --test-threads=1
```

Особенно проверить действующие:

- `ttl_is_computed_once_and_expires_only_after_the_lower_bound`;
- `conditional_ttl_extension_preserves_the_previous_deadline_and_refuses_mismatch`;
- `stale_deadline_ticket_cannot_remove_a_persisted_replacement`;
- `owner_serializes_if_absent_and_replays_mismatch_without_a_second_decision`;
- `plan020_exclusions_and_ordinary_cost`;
- полный набор `plan021_legacy_` и принятый набор PLAN-022.

**B2/B3, новые проверки после добавления файлов**

```powershell
cargo +1.94.0 test --locked -p hydracache --test map_mutation_075 -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-testkit --test map_mutation_differential_075 --test value_plane_model_075 --test value_plane_service_075 --test value_plane_differential_075 -- --test-threads=1
```

**C1**

```powershell
cargo +1.94.0 test --locked -p hydracache-client-protocol --tests
cargo +1.94.0 test --locked -p hydracache-client --test conformance
cargo +1.94.0 test --locked -p hydracache-client-transport-axum --test protocol_compat
cargo +1.94.0 test --locked -p hydracache-client-plane-spike --test contract_schema --test generation_compatibility
cargo +1.94.0 test --locked -p hydracache-server --lib -- plan021_legacy_ --test-threads=1
cargo +1.94.0 xtask client-plane-compat-check --manifest-only
cargo +1.94.0 xtask client-schema-check
git diff --check
```

В C1 не запускать генерацию с `--write`.

Для каждого изменённого пакета выполнить `check` и `clippy` с `--locked --all-targets`. Уточнение к §15 плана — `hydracache` имеет взаимоисключающие allocator features и явный `compile_error!` в `C/lib.rs:477–482`. Команду с `--all-features` для этого пакета заменить проверками совместимых профилей по отдельности. Диагностическую конфигурацию сервера проверить отдельно.

### 11.5. Доказательства

Сохранить в `D/od7-local-plan021/B1/`, `B2/`, `B3/`, `C1/`:

- точный HEAD, состояние поверх HEAD и отдельный diff этапа;
- `commands.md`, версии инструментов, коды завершения;
- `before.log`, `after.log`, перечень фактически выполненных тестов;
- SHA-256 прежних тестовых исходников до и после;
- `sensitivity.md`;
- `history.json` с последовательностями, seed, версиями и событиями;
- `resources.json` с дельтами и расходом памяти;
- `fixtures.manifest.json` для C1;
- независимое заключение по K4–K9 и старым байтам K12.

Нулевая выборка, только пропущенные тесты и ошибка компиляции не считаются прохождением.

---

## 12. Порядок приёмки и условия остановки

```text
Принятый A
    ↓
B1 — машинный контракт
    ↓
B2.1 — чистое решение и таблица
    ↓
B2.2 — embedded и local
    ↓
B2.3 — member ← принятый PLAN-022 и передача файлов
    ↓
B3 — независимое сравнение
    ↓
C1 — COMPAT и закреплённые старые образцы
    ↓
C2 — кодеки и формы
```

Подготовку B3 и старых архивов C1 разрешить раньше. Финальная приёмка остаётся последовательной.

**Остановить зависимый участок**, если:

- изменились база или принадлежащие другому исполнителю файлы;
- для прохождения требуется изменить старые ожидания тестов;
- появился дополнительный lookup старого PUT/DELETE;
- изменились TTL, версия, метрики, порядок отказов или поведение lock service;
- условная операция получает успех через Legacy;
- повтор исполняет мутацию заново либо выдаёт новый результат вместо первоначального;
- изменились прежние байты или сертификаты;
- образец требуется перезаписать новым кодеком;
- без увеличения действующих ограничений невозможно провести допуск;
- требуется ослабить ReadIndex, обязательные ACK или ограждение эпохи.

Приёмка B соответствует K4–K8. Приёмка C1 закрывает регистрацию и исходную базу K9, подготавливает проверку K12. Полная совместимость новых кодеков ещё не доказана.

---

## 13. Решения владельца продукта

1. **Согласовать §§17.2–17.4 до C.** Рекомендую принять предложенные `MapRetryHandle`, исходную область повтора, восстановление через `repair_token` и отдельный `OwnerCallV2`. Сессии K7 оставить за пределами текущего расширения.
2. **Определить распределённый учёт 4096 исходов арендатора.** Для закрытых испытаний рекомендую предложенное в §11.4 статическое распределение — 31 партиция по 16 исходов и 240 по 15. Отдельно измерить отказы горячих партиций. Для рабочего профиля требуется доказанный механизм учёта.
3. **Согласовать формат проверки предыдущей версии ключа из PLAN-024 A3.** Рекомендую включить его в общее изменение `Mutation/ReplicaApply` v3 после воспроизведения дефекта. Это позволит избежать повторной смены формата.
4. **Согласовать политику недостаточной ёмкости для больших `previous`.** Рекомендую явный отказ до эффекта с сохранением действующих лимитов. Решение об отдельном хранении больших ответов или повышении бюджета принимать только после измерений.

Значения TTL по умолчанию, `Updated` для `setTtl`, сохранение `previous` в существующем исходе и выключенный распределённый профиль уже согласованы. D5, OD-7 и OD-2 сохраняются.

**Итоговое поручение на ближайший этап — B1, затем B2.1 и B2.2 без пересечения с PLAN-022. Серверную часть B2 принимать на обновлённой базе после закрытия замечаний по Legacy и deadline.**
