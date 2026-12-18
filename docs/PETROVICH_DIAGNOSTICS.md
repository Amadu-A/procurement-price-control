<!-- docs/PETROVICH_DIAGNOSTICS.md -->
# Диагностика одного раздела «Петровича»

Один запуск из корня проекта открывает https://petrovich.ru/catalog/12106/ в новой сессии, в одной вкладке и один раз. Каждый этап запускается отдельно. Скрипт не читает расписание, не ставит задание, не импортирует данные. Из рабочего адаптера вызываются только функции разбора HTML из памяти. Не требуется перезапуск сервисов.

## Перед началом

Проверьте, что нет активного обхода, до следующего планового запуска достаточно времени и предыдущая проверка не выявила запрет дальнейшего доступа. На aistation для проверки расписания доступна команда чтения.

```bash
bash scripts/compose.sh exec -T postgres sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
BEGIN READ ONLY;
SET LOCAL TIME ZONE 'UTC';
select now(),ss.code,ss.enabled,ss.last_attempt_at,ss.next_refresh_at,ss.last_checked_at,j.status,j.kind,j.created_at,j.finished_at from supplier_sources ss left join processing_jobs j on j.source_id=ss.id where ss.code='petrovich' order by j.created_at desc limit 4; select kind,status,count(*) from processing_jobs where status in ('running','queued') group by 1,2;
COMMIT;
SQL
```

Используйте Python 3.12 с установленными зависимостями проекта и Chrome for Testing соответствующей платформы. Пути ниже соответствуют установкам для контрольного сравнения. Если нужна оконная сессия Linux без физического дисплея, требуется установленный Xvfb. Опция `--headless` меняет режим, фиксируйте это различие. Сохраните заводские настройки сети и чистое состояние сессии. Не указывайте личный профиль.

## 1. Windows, локальный Playwright

```powershell
$root = Join-Path $PWD '.tmp'
'temp','logs','reports','pycache','pytest_cache','coverage','ruff_cache','browser' | ForEach-Object { New-Item -ItemType Directory -Force (Join-Path $root $_) | Out-Null }
$env:TEMP=$env:TMP=$env:TMPDIR="$root/temp"
$env:PYTHONPYCACHEPREFIX="$root/pycache"
$env:RUFF_CACHE_DIR="$root/ruff_cache"
$env:COVERAGE_FILE="$root/coverage/.coverage"
$env:PYTEST_ADDOPTS="-o cache_dir=.tmp/pytest_cache"
& .tmp/venv-312/Scripts/python.exe -m scripts.diagnose_petrovich --driver playwright --binary "$env:LOCALAPPDATA/ms-playwright/chromium-1248/chrome-win64/chrome.exe"
```

## 2. aistation, локальный Playwright

Эта проверка нужна и при успехе в Windows. В конфигурации с изолированной сетью Grid браузер на самом узле позволяет проверить прямой доступ без изменения сети контейнера. Переменные окружения ниже используются и на шаге 4.

```bash
mkdir -p .tmp/{temp,pycache,logs,ruff_cache,coverage,pytest_cache,browser,resources,reports/petrovich-diagnostics}
export PYTHONPATH="$PWD:$PWD/.tmp/venv-312-docker/lib/python3.12/site-packages" PYTHONPYCACHEPREFIX="$PWD/.tmp/pycache" TMPDIR="$PWD/.tmp/temp" TMP="$PWD/.tmp/temp" TEMP="$PWD/.tmp/temp" COVERAGE_FILE="$PWD/.tmp/coverage/.coverage" RUFF_CACHE_DIR="$PWD/.tmp/ruff_cache" PYTEST_ADDOPTS="-o cache_dir=.tmp/pytest_cache"
PY="$HOME/.local/share/uv/python/cpython-3.12.15-linux-x86_64-gnu/bin/python3.12"
CHROME="$HOME/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome"
xvfb-run -a -e .tmp/logs/petrovich-xvfb.log "$PY" -m scripts.diagnose_petrovich --driver playwright --binary "$CHROME" </dev/null
```

## 3. Windows, Selenium только при отсутствии списка на шаге 1

Используйте совместимый ChromeDriver из Chrome for Testing, распакованный в `.tmp/temp/chromedriver-win64`. Пакет Selenium нужен только для шагов 3 и 4. Устанавливается во временный каталог, вне среды проекта.

```powershell
uv pip install --python .tmp/venv-312/Scripts/python.exe --target .tmp/temp/petrovich-selenium 'selenium==4.55.0' --cache-dir .tmp/temp/uv-petrovich
$env:PYTHONPATH="$PWD/.tmp/temp/petrovich-selenium;$env:PYTHONPATH"
& .tmp/venv-312/Scripts/python.exe -m scripts.diagnose_petrovich --driver selenium --binary "$env:LOCALAPPDATA/ms-playwright/chromium-1248/chrome-win64/chrome.exe" --chromedriver "$PWD/.tmp/temp/chromedriver-win64/chromedriver.exe"
```

## 4. aistation, Selenium Remote только при отсутствии списка на шаге 2

Клиент запускается на узле, Chromium работает в существующем Grid с его штатной сетевой изоляцией. Команда рассчитана на одну частную сеть браузерного сервиса. Внутренний порт соответствует `SUPPLIER_BROWSER_URL` проекта. Не публикуйте его наружу.

```bash
"$HOME/.local/bin/uv" pip install --python "$PY" --target .tmp/temp/petrovich-selenium 'selenium==4.55.0' --cache-dir .tmp/temp/uv-petrovich
GRID_ID=$(bash scripts/compose.sh ps -q procurement-browser </dev/null)
GRID_IP=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$GRID_ID")
test -n "$GRID_IP"
export SUPPLIER_BROWSER_URL="http://$GRID_IP:4444"
export PYTHONPATH="$PWD/.tmp/temp/petrovich-selenium:$PYTHONPATH"
"$PY" -m scripts.diagnose_petrovich --driver selenium --grid </dev/null
```

## 5. aistation, локальный ChromeDriver в Xvfb

Это самостоятельный эксперимент для заранее согласованного свободного окна. Проверьте расписание перед переходом. Рабочие контейнеры не требуются для запуска браузера. Используйте окружение хоста из шага 2, отдельную установку Selenium и ChromeDriver из Chrome for Testing для Linux той же версии, что и Chrome. Проверяйте версии с помощью `--version`. Переменную `DRIVER` задайте путём к распакованному исполняемому файлу. Не задавайте `--grid`, `--headless` и пользовательский профиль.

До живой проверки выполните тесты ниже. Для проверки окна без сети можно в отдельном процессе Python временно направить переменную модуля `TARGET` на `file:`-адрес локальной фикстуры, поместить разметку 603758 внутрь `#product-list-content` и вызвать `main()`. В отчёте должны быть одно окно, события документа, код 603758 и две цены. Для штатного CLI адрес фиксирован. Команда одного разрешённого живого запуска выглядит так.

```bash
xvfb-run -a "$PY" scripts/diagnose_petrovich.py --driver selenium --binary "$CHROME" --chromedriver "$DRIVER" --wait-seconds 15 </dev/null
```

ChromeDriver включает пассивный журнал до единственного вызова get. Для локального запуска браузер использует чистый временный профиль внутри каталога диагностики в `.tmp/`. Закрытие WebDriver и удаление каталога выполняются и при исключении. Временную установку Selenium и драйвера удаляйте только при подтверждённом владении ей. Существующие браузеры, чужие профили и каталоги не трогайте.

Время в `since_navigation_s` измерено от возврата get до начала соответствующего чтения DOM. При `--wait-seconds 15` сохраняются `dom`, `at_10s` и `after`. Чтение и разбор промежуточного состояния входят в общую выдержку. Поле `wait_s` отражает фактическую выдержку. Статусы главных документов и автоматических переходов приведены в `documents` и `automatic_documents`. Признак `qrator.observed` означает, что измерен статус ответа validate. Отсутствие результата проверки, пустая страница и ошибка DNS сами по себе не подтверждают отказ сайта. При окончательном отказе не повторяйте навигацию.

## Интерпретация и проверка

- Навигация ограничена 30 с. Первый замер выполняется после DOMContentLoaded (у WebDriver — eager) либо по ошибке. Затем страница работает без взаимодействия в течение указанного числа секунд, по умолчанию 10. Самостоятельные запросы и перенаправления страницы записываются отдельно. При 429 соблюдайте Retry-After. При прямом запрете дальнейшего доступа прекратите соответствующие проверки. Не повторяйте навигацию при отказе и не взаимодействуйте с CAPTCHA или формой входа.
- В `.tmp/reports/petrovich-diagnostics/<система>-<драйвер>-<UTC>/` лежат result.json, events.json, screen.png при доступности снимка и fragment.html с очищенным фрагментом первой карточки либо заголовком и видимым текстом страницы. Время t отсчитывается от старта браузерного сценария. Значение null для status означает отсутствие измеренного HTTP-статуса. Признак pending помечает запросы без ответа или ошибки к завершению наблюдения, для них указано время начала запроса. Проверьте снимок перед передачей. Журнал исключает параметры URL, полные заголовки, тела запросов и сообщения консоли. Диагностические признаки короткого ответа 403 в Playwright извлекаются из уже полученного ответа.
- Сопоставьте dom и after. Счётчик count показывает число узлов в списке, visible — узлы с геометрией без скрытой видимости, unique_codes — число разных цифровых кодов. Для успеха проверьте видимые коды, фрагмент и примеры реальных товаров. analysis.parsed показывает результат item, analysis.moscow — отдельный результат extract с проверкой региона, страницы и пагинации. Город без подтверждения не приравнивается к Москве. Ноль карточек при 200 не доказывает доступность.
- Синтаксис и тесты не требуют доступа к сайту.

```powershell
& .tmp/venv-312/Scripts/python.exe -m compileall -q scripts/diagnose_petrovich.py tests/test_diagnose_petrovich.py
& .tmp/venv-312/Scripts/ruff.exe check scripts/diagnose_petrovich.py tests/test_diagnose_petrovich.py
& .tmp/venv-312/Scripts/python.exe -m pytest -q tests/test_diagnose_petrovich.py tests/test_petrovich.py
```
