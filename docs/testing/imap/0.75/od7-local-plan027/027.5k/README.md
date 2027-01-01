# K17 и K18 · Перенос, повторное открытие и события

Расписания и ожидаемые результаты заданы в [архитектуре b3, раздел 9](../027.5b/b3/architect.md). Код журнала, дельт и переноса заранее не меняется.

01.01.2027 отдельный запрос архитектору на разбор пробелов остановил фильтр OpenAI («possible cybersecurity risk»). Запрос не повторялся. Уже принятые тесты, которые закрывают часть требований:

| Требование | Существующие тесты |
|---|---|
| Открытие после подтверждённой записи | `plan020_reopen_after_confirmed_put`, `plan022_reopen_preserves_pending_and_certified_history` |
| Остановка каждой копии на границах записи | `plan022_restart_each_copy_at_durable_boundaries` |
| Старый захват и перенос | `plan022_late_capture_accepts_q_after_delayed_follower_proposal`, `plan022_late_capture_repair_seals_p_without_q`, `plan022_repair_does_not_send_uncertified_m`, `plan022_reopened_old_capture_recovers_certified_pending`, `plan022_handoff_never_loses_certified_predecessor` |
| Одна дельта на запись | `plan022_capture_before_and_after_install_has_one_delta` |

Открыто: те же границы для переустановленной записи (P′ после чужой смены эпохи), снимок с хвостом и событие P′.
