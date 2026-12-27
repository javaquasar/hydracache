# PLAN-019 · свидетельства

27.12.2026 · [План](../../../../plans/0.75/PLAN-019.md) · [Ревью и оценка](../od7-plan009-018-review.md)

База `a8bb622f94c7d067e295bfaba7e06b3f0a99799c`. SHA-256 проверенного изменения (`git diff -- crates`, затем `imap_put_route_fixture.rs`) `b4521705b4b595492803665c240817b82203e2205a68e370dcc15641cc1c4746`.

## Проверки итогового кода

| Проверка | Результат |
|---|---|
| Сервер, `--lib` на Windows, обычная сборка и `od7-read-trace` | 263 и 347 прошли, по 5 ignored |
| `hydracache-cluster-raft`, все тесты | Прошли |
| `imap_read_barrier_075`, `imap_partition_topology_075`, клиент `reconnect_repair` | 2, 4 и 5 прошли |
| Clippy на Linux с `-D warnings`, все features и без них | Прошёл |
| Валидатор трасс M3 на Linux | 16 прошли |
| Прямой PUT у лидера и фолловера, повторы | 160 из 160 |
| Форматирование двух пакетов, `git diff --check` | Прошли |

Не запускались: живой M3, AX42, `cargo xtask verify`. Цена обычного PUT и длительность удержания `lane.writer` не измерены. Clippy на Windows падает в файлах, которых изменение не касается.

## Отчёты

- Архитекторы: [первый](architect-1.md), [второй](architect-2.md).
- Тестировщик: [этап 1](stage1/21-tester-report.md), [этап 2](stage2/51-tester-report.md), [после доработки](round2/51-tester-report.md).
- Ревьювер: [возврат](review/reviewer-1.md), [принятие](review/reviewer-2.md).

Отчёты сохранены дословно, пути в них указаны от корня репозитория. Логи, на которые они ссылаются, лежат в архиве.

## Архив

Комплект `od7-m3-plan019-075-20261227-01`, прочитан обратно и сверен.

| Файл | SHA-256 |
|---|---|
| checks.zip, логи и патчи всех кругов, 237 файлов | `3b90cde119ffec92180f9edf0ef81a9f099c42f9e0c266c879aa6e9c34c5317c` |
| tracked.patch | `8007fbc6fb5d877f81f4f9b9e4cb1d6fc9e2af8b7b08a3bae496aa3f962c7d5e` |
| imap_put_route_fixture.rs | `3d7a4e68bb488fd9eed39e9d1f0f0b3f3b32d3db762b4906cb3346ee69611da5` |
| source-a8bb622f9.tar | `473bd045f00a633ddac3cf49c9dc17e44193991ee87027f0100ce3d37c9e725f` |
