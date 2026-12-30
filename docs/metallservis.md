<!-- docs/metallservis.md -->
# Московский прайс МЕТАЛЛСЕРВИС

АО «МЕТАЛЛСЕРВИС», ИНН 7721040281, КПП 772101001. В архиве нет ИНН
выставляющего счёт продавца. Перед договорной привязкой проверьте контрагента.
Профиль не назначает GUID 1С, производителя, артикул или MPN.

## Первое включение и проверка

Из корня проекта после запуска сервиса выполните первую команду один раз.
Регистрация ставит первое обновление в общую очередь. Повторная регистрация
сохраняет UUID и настройки и не запускает вторую загрузку.

```bash
bash scripts/compose.sh exec -T procurement-api python -m app.cli metallservis register
bash scripts/compose.sh exec -T procurement-api python -m app.cli metallservis status
```

В разделе «Поставщики» найдите ИНН и откройте «Прайсы МЕТАЛЛСЕРВИС».
«Обновить прайс» использует тот же worker и блокировку, что и плановая проверка.
Начальное расписание — суббота, 04:00 UTC (07:00 Москвы). Для его изменения
выберите день и время и нажмите «Сохранить расписание».

Один запуск читает московскую страницу https://mc.ru/price/msk и один общий
ZIP с учётом robots.txt. Книги из сторонних ссылок не загружаются. Время в F3
интерпретируется по Москве. В истории книг и сводке задания доступны исходные
данные, контрольные суммы и результат проверки. BIFF читается по печатным
страницам, слева направо по блокам. Каталог определяется по внутренней шапке.
Технические параметры извлекаются из текста и колонок без VLM.

Нераспознанная структура, потеря обязательной или уже принятой книги, сокращение
числа положительных строк, позиций или строк книги более чем на 10% и повреждение
архива прерывают публикацию. Проверяйте ошибку источника и сводку задания.
Прошлый снимок остаётся доступным. Не меняйте контрольные данные ради новой редакции.

## Применение цены

Цены в рублях с НДС без предположения о ставке. Размер и исходная единица
показаны отдельно от названия. Одинаковая сумма с нескольких строк отображается
один раз со всеми координатами. Несколько разных сумм требуют выбора тарифа
при заполнении цен. При утверждении система проверит его актуальность.
Ноль и пустая цена не являются доступным тарифом. Некондиция требует явного выбора.
Цена за тысячу применяется к количеству штук без округления до упаковки. Для
теоретической тонны нет пересчёта в физическую. Порог сортового проката
проверяется на каждой позиции отдельно.

## Сверка и возврат публикации

```bash
bash scripts/compose.sh exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
BEGIN READ ONLY;
SELECT p.id,p.accepted_at,p.is_current,p.sha256,p.path IS NOT NULL AS stored
FROM price_lists p JOIN supplier_sources s ON s.id=p.source_id
WHERE s.adapter='metallservis' ORDER BY p.accepted_at DESC LIMIT 5;
SELECT count(*) AS offers,count(distinct o.source_item_key) AS keys,
       count(distinct o.product_id) AS cards,
       count(*) FILTER (WHERE jsonb_array_length(o.source_details->'metallservis'->'prices')>1) AS multiple,
       count(*) FILTER (WHERE jsonb_array_length(o.source_details->'metallservis'->'prices')=0) AS no_price
FROM supplier_offers o JOIN supplier_sources s ON s.id=o.source_id
WHERE s.adapter='metallservis' AND o.is_available_in_source;
COMMIT;
SQL
```

Для возврата укажите UUID нужного принятого прайса с сохранённым ZIP.
Операция создаёт задание разбора локального архива, проверяет SHA-256 и
публикует выбранный комплект через обычную транзакцию. История сохраняется.
Следующее обновление с сайта снова проверит актуальную редакцию.

```bash
bash scripts/compose.sh exec -T procurement-api python -m app.cli metallservis restore "${PRICE_LIST_ID:?Укажите UUID принятого прайса}"
bash scripts/compose.sh exec -T procurement-api python -m app.cli metallservis status
```
