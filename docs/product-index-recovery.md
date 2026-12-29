<!-- docs/product-index-recovery.md -->
# Товарный индекс. Контроль, продолжение и восстановление

Команды выполняет оператор на aistation из `~/projects/procurement-price-control`.
PostgreSQL хранит каталог и обязательства по доставке изменений. Для каждой
карточки с `archived_at IS NULL` нужна одна точка с тем же UUID, в том числе
при временной потере всех видимых предложений. История цен хранится отдельно.
Доступность товара для закупки проверяется заново по данным PostgreSQL.

## Перед запуском

```bash
bash scripts/compose.sh ps
for service in procurement-api procurement-worker; do
  bash scripts/compose.sh exec -T "$service" cat /app/BUILD_SHA
done
bash scripts/compose.sh exec -T procurement-api alembic current
```

Проверьте одинаковые SHA, наличие миграции `0029`, доступность worker и запас
места под исходную и новую коллекции, снимок и временные файлы Qdrant.
Завершите уже идущую массовую загрузку. Очередные изменения каталога могут
поступать во время сборки. Исключите одновременный выпуск кода или другую сборку.

Сохраните имена и состав алиасов, метаданные, ревизии, UUID заданий, состояние
обеих очередей и проверяемую копию прежней рабочей коллекции. Сохраните
исходный эталон Embedding. Перед переключением убедитесь, что снимок можно
прочитать. Учтите, что `compose.yaml` монтирует только хранилище Qdrant.
Выгрузите файл из контейнера на хост до пересоздания сервиса.

Откройте **Настройки → Поиск товаров** или
`GET /api/v1/specification-pricing/index` с правами оператора. Сверьте
`qdrant_available`, `embedding_available`, `compatible`, `reason`, `mode` и
`collection`. В режиме `local` остаются артикулы и локальный поиск.
`active` и `indexed` помогают оценить объём. Совпадение чисел не доказывает
равенства UUID и содержимого. `last_sync` относится к успешному `full` или
`sync` именно для активной коллекции. Даты проверки и последней ошибки
уточняйте по `checked_at` и журналу задания.

### Режимы работы

- **Полная сборка.** Один раз нажмите «Построить полный индекс» либо отправьте
  `POST /api/v1/specification-pricing/index?mode=full` из сессии оператора
  с CSRF и уникальным `Idempotency-Key`. Сохраните `job_id` из ответа 202.
  При потере ответа используйте тот же ключ и те же параметры.
- **Синхронизация.** При наличии рабочей цели и изменений планировщик ставит
  `sync`. Во время полной сборки доставку в совместимую рабочую коллекцию
  выполняет сам обработчик сборки. При несовместимости изменения сохраняются.
- **Выборка.** `mode=sample` работает с отдельным тестовым алиасом.
  Функции массового обогащения карточек и сборки справочника характеристик
  здесь не запускаются.

## Что означают фазы полной сборки

| Фаза | Действие обработчика |
| --- | --- |
| `scan` | Регистрирует поколение до первой страницы. Строит векторы в отдельной коллекции и сохраняет курсор UUID. |
| `catchup` | Повторно читает актуальные карточки изменённых UUID, включая вставки позади курсора, удаления и архив. |
| `verify` | Сверяет обе стороны в одном порядке UUID, проверяет payload, fingerprint, размерность, конечность и ненулевую норму векторов. Отложить расхождение можно только при наличии версии в журнале. |
| `publish` | Доставляет остаток изменений. После проверки совместимости и поиска под коротким барьером проверяет исходную цель и пустой остаток поколения, меняет алиас одной операцией и повторно читает его. |
| `post` | Повторяет потоковую сверку уже для рабочего индекса. |
| `drain` | Подтверждает оставшиеся изменения. При непрерывных записях проверьте доставку следующей порции отдельно. |
| `done` | Проверьте статус `succeeded`, фактический алиас и контрольный поиск. |

В `processing_jobs.progress` поля `processed` и `embedded` относятся к основному
проходу, `replayed` и `replayed_embedded` к повторной доставке, `active` и
`active_embedded` к рабочей очереди. При параллельной правке счётчик
`verified` может быть меньше количества точек. Затронутый UUID проверяется
отдельно до подтверждения его версии. Для оценки результата сопоставляйте
`post_verified`, подтверждения, обе очереди и конечное число точек.

Миграция `0029` сохраняет прежний хвост `product_index_changes`. Триггеры
в той же транзакции обновляют `product_index_journal` по UUID, даже если
транзакция началась до регистрации поколения. Для каждой новой версии
создаётся случайный UUID. Подтверждение старой версии не затрагивает новую.
При переносе предложения обновляются обе стороны. Смена суммы сама по себе
не требует нового вектора. Журнал хранит последнюю версию каждого изменённого
UUID, включая удаления. Новое поколение может воспроизвести и те изменения,
которые уже доставлены прошлому поколению.

При публикации блокируется только очередь, ожидание блокировки ограничено
450 мс, сетевое окно переключения — двумя секундами. Если запись каталога
попала за границу переключения, её получит уже рабочая очередь. При потере
ответа о переключении проверяйте фактический алиас. Если он уже на целевой
коллекции, обработчик завершает фиксацию в PostgreSQL. При посторонней цели
остановитесь и выясните, кто изменил алиас.

## Диагностика в PostgreSQL

Команда читает состояние в одном снимке UTC. Она выводит последние задания,
текущую очередь, остаток для последнего зарегистрированного поколения и
несколько примеров. Чтобы проследить конкретный UUID, ограничьте последнюю
выборку по `product_id`.

```bash
bash scripts/compose.sh exec -T postgres sh -ec \
  'exec psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -P pager=off' <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL TIME ZONE 'UTC';
SELECT now() AS observed_at, count(*) AS expected
FROM products WHERE archived_at IS NULL;
SELECT id, parameters->>'mode' AS mode, status, started_at, finished_at,
       progress->>'phase' AS phase, progress->>'stage' AS stage,
       progress->>'processed' AS processed, progress->>'embedded' AS embedded,
       progress->>'verified' AS verified, progress->>'post_verified' AS post_verified,
       progress->>'replayed' AS replayed, progress->>'active' AS active_deliveries,
       progress->>'collection' AS collection, attempts, retry_at,
       coalesce(error, progress->>'last_index_error') AS last_error
FROM processing_jobs WHERE kind='product_index'
ORDER BY updated_at DESC LIMIT 10;
SELECT count(*) AS pending, min(first_changed_at) AS oldest,
       now()-min(first_changed_at) AS age FROM product_index_changes;
WITH b AS (SELECT * FROM product_index_builds ORDER BY started_at DESC LIMIT 1)
SELECT b.job_id, b.target, b.previous, b.started_at, b.published_at,
       b.pending AS pending_at_start,
       (SELECT count(*) FROM product_index_journal j
        WHERE j.delivered_to IS DISTINCT FROM b.job_id) AS generation_pending
FROM b;
SELECT product_id, version, changed_at, synced_at, delivered_to, delivered_at
FROM product_index_journal ORDER BY changed_at DESC LIMIT 10;
SELECT collection, previous, revision, indexed, index_error
FROM characteristic_registry;
COMMIT;
SQL
```

`pending_at_start` — число записей рабочей очереди при регистрации.
`generation_pending` — число последних версий без подтверждения данному
поколению. После завершения сборки этот показатель может снова расти при
обычном `sync`. Для сегодняшней работы учитывайте `product_index_changes`
и `synced_at`. Для строгого контроля порции зафиксируйте пары
`(product_id, version)` и UTC перед началом. Подтверждённая замена версии
по тому же UUID также покрывает предшествующее состояние. При изменении UUID
во время сверки проверьте доставку последней версии. Время выдачи UUID или
сортировка по времени не устанавливают порядок фиксации транзакций.

## Как продолжить прерванную сборку

Закрытие браузера не прерывает worker. В состояниях `running` и `queued`
проверяйте прогресс, срок аренды и `retry_at`. Для временных ошибок предусмотрено
до трёх попыток. При `failed` устраните причину и убедитесь, что коллекция
сохранилась, совместима с текущей моделью и относится к этому заданию.
Продолжать можно только последнюю полную сборку при отсутствии другого
активного задания. Сохраняются исходный UUID, курсор и подтверждённые версии.

```bash
read -r -p 'UUID прерванного full: ' JOB_ID
bash scripts/compose.sh exec -T procurement-api python - "$JOB_ID" <<'PY'
import asyncio, sys
from uuid import UUID
from app.composition.container import Container
from app.settings import Settings

async def main():
    c = Container(Settings())
    try:
        print(await c.spec_jobs.resume_index(UUID(sys.argv[1])))
    finally:
        await c.engine.dispose()

asyncio.run(main())
PY
```

При несовпадении модели, ревизии, размерности, формата подготовки, метрики
или контрольных векторов запрещена запись в несовместимое пространство.
Новый формат проверяет полные нормированные векторы четырёх фиксированных
текстов. Минимальный косинус сходства составляет 0,999, средний не ниже
0,9995, максимальное покоординатное отклонение до 0,015 включительно.
Для прежнего формата товарного индекса проверяются 256 сохранённых карточек
из 16 диапазонов UUID и воспроизводимость поиска. Подробные критерии заданы
в [проверке старого формата](../app/infrastructure/embedding_compatibility.py)
и [контрольных векторах](../app/infrastructure/embedding_reference.py).
Справочник характеристик имеет собственный формат и отдельный алиас.
Не подменяйте эталон повторной
записью метаданных. При отказе сохраните очередь и используйте доступный
локальный каталог до восстановления совместимой коллекции.

## Откат алиаса через отдельную копию

Выполняйте его только при подтверждённой необходимости. Если сервис уже
показывает рабочую коллекцию, сначала разберите конкретную ошибку очереди.
При отсутствии совместимого снимка сохраните локальный режим, исправьте
причину и выполните проверенную полную сборку. Не откатывайте прайсы или
связи карточек PostgreSQL. Не выполняйте `alembic downgrade` после создания
поколений и не удаляйте журнал.

### 1. Проверить копию и исходную цель

Используйте доверенный снимок **одной** коллекции товаров этой установки
с подтверждёнными именем, датой, контрольной суммой и совместимой версией
Qdrant. Нужен журнал, покрывающий изменения со времени снимка.
Проверьте свободное место также под загрузку в Qdrant. Убедитесь, что
прежний алиас существует и нет работающих заданий индексации или выпуска.
Закрепите текущее **физическое** имя по `GET /aliases` внутри частной сети.

```bash
bash scripts/compose.sh exec -T procurement-api python -c '
import asyncio
from app.infrastructure.specification_search import ProductVectors
from app.settings import Settings
v = ProductVectors(Settings())
print(v.alias, asyncio.run(v.alias_target(v.alias)))
'
read -r -p 'Физическое имя текущей коллекции: ' CURRENT
read -r -p 'Имя файла резервной копии: ' FILE
read -r -p 'SHA256 из журнала копирования: ' DIGEST
[[ "$FILE" == *.snapshot && "$FILE" != */* && "$DIGEST" =~ ^[0-9a-f]{64}$ ]] || exit 1
SNAPSHOT=".tmp/reports/reindex-2912/backup/$FILE"
[[ "$(sha256sum -- "$SNAPSHOT" | cut -d" " -f1)" == "$DIGEST" ]] || exit 1
RESTORE_ID=$(python3 -c 'from uuid import uuid4; print(uuid4())')
printf 'RESTORE_ID=%s CURRENT=%s\n' "$RESTORE_ID" "$CURRENT"
```

Сохраните `RESTORE_ID` и `CURRENT` для продолжения, в том числе при обрыве
соединения. Для этого UUID выделяется только
`<SPEC_INDEX_ALIAS>_restore_<UUID без дефисов>`. Команда загружает файл
через [API снимков Qdrant](https://api.qdrant.tech/api-reference/snapshots/recover-from-uploaded-snapshot)
с параметром [priority=snapshot](https://qdrant.tech/documentation/snapshots/#snapshot-priority).
Запрещено подставлять имя рабочей коллекции или загружать файл повторно
поверх существующей цели. При тайм-ауте сначала выясните состояние цели.

```bash
bash scripts/compose.sh exec -T procurement-api python -c '
import asyncio, sys, httpx
from uuid import UUID
from app.composition.container import Container
from app.settings import Settings

class Snapshot:
    # Docker передаёт поток без длины. Размер дескриптора канала равен нулю.
    read = staticmethod(sys.stdin.buffer.read)

async def main():
    c = Container(Settings())
    try:
        job, current, digest = sys.argv[1:]
        api = c.vectors
        target = api.alias + "_restore_" + UUID(job).hex
        path = "/collections/" + target
        async with c.spec_catalog.index_writer():
            if await c.spec_jobs.latest_index(active=True):
                raise SystemExit("Есть активное задание индексации")
            if await api.alias_target(api.alias) != current:
                raise SystemExit("Активная коллекция изменилась")
            if (await api.call("GET", path + "/exists")).get("exists") is not False:
                raise SystemExit("Цель существует. Перезапись запрещена")
            with httpx.Client(timeout=3600, trust_env=False) as client:
                response = client.post(
                    api.url + path + "/snapshots/upload",
                    params=dict(priority="snapshot", wait="true", checksum=digest),
                    files={"snapshot": (target + ".snapshot", Snapshot())}
                )
                response.raise_for_status()
                if response.json().get("result") is not True:
                    raise SystemExit("Восстановление не подтверждено")
            print(target)
    finally:
        await c.engine.dispose()

asyncio.run(main())
' "$RESTORE_ID" "$CURRENT" "$DIGEST" < "$SNAPSHOT"
```

### 2. Проверить и воспроизвести изменения

Определите функцию в текущем сеансе Bash. При повторном входе верните
прежние значения `RESTORE_ID` и `CURRENT`. Команда `check` записывает
только в отдельную восстановленную коллекцию и журнал поколения.
Она не снимает записи рабочей очереди. Даже уже доставленные в прошлую
коллекцию UUID повторно читаются из PostgreSQL. Если обнаружено расхождение
вне журнала, публикация блокируется.

```bash
recover_product_index() {
  bash scripts/compose.sh exec -T procurement-api python - "$RESTORE_ID" "$CURRENT" "$1" <<'PY'
import asyncio, sys
from uuid import UUID
from app.application.index_rollback import rollback
from app.composition.container import Container
from app.settings import Settings

async def main():
    c = Container(Settings())
    try:
        job, current, action = sys.argv[1:]
        print(await rollback(c.indexing, UUID(job), current, publish=action == "publish"))
    finally:
        await c.engine.dispose()

asyncio.run(main())
PY
}
recover_product_index check
```

Проверьте `target`, `previous`, `verified`, `checked_points` и `published=False`.
Метод `verify_detached` требует отдельной цели без алиасов, совместимого
эталона и неизменившейся активной коллекции. Восстановление выполняется
вручную под сессионной блокировкой единственного писателя. Его UUID
регистрируется в `product_index_builds` без фонового задания в `processing_jobs`.
При обрыве ранее подтверждённые версии сохраняются, сверка запускается заново.

### 3. Переключить и принять

Только после успешной проверки и решения об откате выполните отдельную команду.

```bash
recover_product_index publish
```

Программа вновь проверяет совместимость, состав точек и контрольный поиск.
После переключения она повторно проверяет содержимое, обрабатывает новые
версии и проверяет поиск уже на рабочей коллекции. При обрыве на этом шаге
сначала прочитайте алиас. Если он остался на `CURRENT` или уже указывает на
зарегистрированный `target`, устраните причину и повторите `publish` с той же
парой параметров. Если фактическая цель третья, остановитесь.

Сверьте `published=True`, `indexed`, `post`, обе очереди и режим `semantic`.
После ручного отката время штатной синхронизации обновится при следующем
успешном задании для этой физической цели. Проверьте известную товарную
позицию семантическим запросом без артикула, точный артикул, видимость
предложений и поиск по известному алиасу характеристик. Отдельно проверьте
случай недоступности зависимости на изолированной установке.

## Когда можно удалить предыдущую коллекцию

Только после приёмки, проверки восстановления и освобождения всех ссылок.
Защитите активные и резервные цели, текущие алиасы, сохранённые задания
поиска с физическим именем, возобновляемые сборки и поля
`characteristic_registry.collection`, `previous`, `build`. Перед каждой
адресной операцией заново проверьте владение, алиасы и задания под блокировкой
писателя. После операции снова проверьте обе рабочие цели и поиск.
Одного префикса имени или отсутствия алиаса недостаточно для удаления.
