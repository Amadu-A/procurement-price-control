<!-- docs/PETROVICH_DIAGNOSTICS.md -->
# СТД «Петрович» · проверка без рабочего импорта

**При проверке релиза не нажимайте «Обновить каталог» или «Продолжить обход» и не отправляйте POST для рабочего источника.** Полный проход запускает владелец после согласования доступа с поставщиком. [Управление и восстановление](PETROVICH.md).

## Состояние службы и источника

Выполняйте команды из корня проекта на Linux. Они не открывают сайт магазина.

```bash
git rev-parse HEAD
bash scripts/compose.sh ps
bash scripts/compose.sh exec -T procurement-api cat BUILD_SHA
bash scripts/compose.sh exec -T procurement-worker cat BUILD_SHA
sha256sum examples/petrovich_reestr.json
bash scripts/compose.sh exec -T procurement-worker sha256sum examples/petrovich_reestr.json
bash scripts/petrovich-browser.sh ready
```

Сверьте `revision` с версией приложения и `registry` с SHA-256 исходного реестра. Ответ `ready=true` подтверждает готовность локального обработчика. Поле `busy` показывает, занят ли сеанс. При запуске служба проверяет DOM пустой вкладки `about:blank` и удаляет её профиль. Проверка связи из worker при развёртывании не создаёт задание. При отсутствии сокета проверьте состояние cron, наличие метки `procurement-price-control:petrovich` в crontab пользователя проекта и журнал `.tmp/logs/petrovich-service.log`.

Выполните сверку до обновления и после штатного цикла планировщика. Счётчики относятся только к серии `petrovich`. При обнаружении активного пользовательского задания отложите обновление.

```bash
bash scripts/compose.sh exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
BEGIN READ ONLY;
SET LOCAL TIME ZONE 'Europe/Moscow';
SELECT now(), s.id AS supplier, ss.id AS source, ss.code, ss.enabled, ss.revision,
       ss.config->>'listing_activated' AS activated, ss.refresh_interval_hours,
       ss.last_attempt_at, ss.last_checked_at, ss.next_refresh_at, ss.last_error
FROM supplier_sources ss JOIN suppliers s ON s.id=ss.supplier_id
WHERE ss.code='petrovich';
SELECT j.id, j.actor, j.status, j.created_at, j.finished_at,
       j.progress->>'stage' AS stage, j.progress->>'pages' AS pages
FROM processing_jobs j JOIN supplier_sources ss ON ss.id=j.source_id
WHERE ss.code='petrovich' ORDER BY j.created_at DESC LIMIT 5;
SELECT count(*) AS files, max(p.accepted_at) AS last_publication
FROM price_lists p JOIN supplier_sources ss ON ss.id=p.source_id
WHERE ss.code='petrovich';
SELECT count(DISTINCT o.id) AS offers, count(DISTINCT o.product_id) AS products,
       count(v.id) AS versions, count(v.retail_price) AS prices
FROM supplier_offers o JOIN supplier_sources ss ON ss.id=o.source_id
LEFT JOIN offer_versions v ON v.offer_id=o.id
WHERE ss.code='petrovich';
SELECT count(*) AS pending FROM product_index_changes i
WHERE EXISTS (SELECT 1 FROM supplier_offers o JOIN supplier_sources ss ON ss.id=o.source_id
              WHERE o.product_id=i.product_id AND ss.code='petrovich');
COMMIT;
SQL
```

До первого ручного прохода ожидаются `activated=false`, нулевой интервал и пустой следующий срок. Перезапуск не должен создать новый обход, прайс, предложение, цену или задание индексации Петровича. Старый отказ остаётся в журнале. В «Поставщиках» у оператора видна активная кнопка **Обновить каталог** и статус **Ожидает первого запуска**. Для просмотра существующего задания используйте `GET /api/v1/jobs/{job_id}` или команду с UUID из журнала.

```bash
bash scripts/compose.sh exec -T procurement-api python -m app.cli job "$JOB_ID"
```

## Изолированные проверки

Штатные команды качества — `./ops/check-quality.ps1` в Windows и `bash scripts/test.sh` в Linux. Внешний доступ к магазину для проверки парсера не нужен. Сценарии включают разбор сохранённой разметки, проверку региона, цен, страниц, условий остановки и календаря.

Для полной приёмки `tests/test_petrovich_acceptance.py` требуются **отдельные** PostgreSQL, очередь и Qdrant, тестовый браузер и оригинал реестра. Не подставляйте рабочие адреса БД или коллекций. Здесь разрешено нажимать кнопку только в тестовом интерфейсе. Переходы по 2 775 разделам имитируются с управляемым временем. Файл `simulation.json` содержит тип очереди, итоги двух этапов, проверенные ID и расчёты. Повторный разбор сохранённой выборки в тестовой БД не подтверждает текущие цены сайта.

## Разграничение ответов сайта

| Наблюдение | Действие |
|---|---|
| Первый документ вернул 401 | Дождаться самостоятельного завершения проверки сайта. Нужны ответ 200, московский адрес, подтверждённая сессия и город. |
| Фоновый 401 для GET профиля | Допускается только для XHR или fetch по точному пути версии профиля на `api.petrovich.ru` при успешно открытом публичном каталоге. |
| Другой 401, HTTP 403, 429, CAPTCHA, сообщение об отказе | Завершить сеанс. Сохранить код, вид ресурса, этап и срок ожидания, если он задан. Не менять профиль или адрес подключения для повторных попыток. |
| HTTP 200 без подтверждённого DOM | Не считать пустым разделом. Проверить город, видимый список, явное сообщение о пустой выдаче или навигацию родителя. |
| Число уникальных кодов расходится со счётчиком сайта | Исключить весь незавершённый раздел из публикации. Проверить `failures`, номер страницы и причину в журнале. |

В новых записях `progress.retry_after_kind` различает `seconds`, `date`, `absent` и `invalid`. Поле `supplier_retry_at` заполняется только для двух первых случаев. В `observed_at` сохраняется время ответа в UTC, в `response_id` — сокращённый хеш идентификатора ответа при его наличии. Для сверки с `.tmp/logs/petrovich-service.log` ищите UUID задания без дефисов. Ранее служба не записывала эти метаданные. Сравнивайте с `operation_log` и `processing_jobs`. Успешная проба пустой вкладки не свидетельствует о доступности каталога.

## Контроль четырёх разделов

Для этой редакции разрешённый контроль уже выполнен. **Не повторяйте его после отказа.** В единственной проверке новой службы на aistation 21.12.2026 запрос XHR `POST moscow.petrovich.ru/__qrator/validate` получил HTTP 403 на этапе открытия московской сессии. До первого раздела браузер не дошёл. Причина решения на стороне поставщика неизвестна. Для обращения в поддержку укажите время, домен, путь, метод и статус. Не передавайте cookies, заголовки авторизации, личный профиль или полный сетевой журнал.

В более раннем исследовании в отдельной сессии сайт открыл пять страниц. В разделах 12106, 12104 и 94777250 тогда нашлись 40, 16 и 4 товара соответственно. Раздел 245635348 показал навигацию. Эти результаты не доказывают доступность новой сессии или разрешение на еженедельную обработку всего реестра.

Режим `--four-sections` модуля `scripts.check_petrovich_moscow` предназначен исключительно для отдельно разрешённой проверки в изолированном окружении. Клиент и служба ограничивают контроль этими четырьмя ID и пагинацией. Рабочие БД, очередь, хранилище прайсов и Qdrant не подключаются. В каталоге отчётов `.tmp/reports/petrovich-production/` маркер `sample-started` защищает от повторного запуска. В `live.json` сохраняются статусы, этапы, длительность и доступные признаки оформления цен. В `sample.json` попадают только полученные строки. Отсутствие строк при отказе не свидетельствует об отсутствии товаров или цен у поставщика.

Прежний инструмент `scripts/diagnose_petrovich.py` исследовал один раздел на исходном домене. Он открывает сайт при запуске. Для проверки московской службы и при отказе в доступе не используйте его как запасной способ получения данных.
