#!/usr/bin/env bash
# scripts/petrovich-deploy.sh
# Подключается через source в up.sh и при отдельной установке либо снятии службы.
petrovich_defer() {
    printf 'Развёртывание отложено. Петрович · %s. Повторите после освобождения службы и задания.\n' "$1" >&2
    exit 75
}

petrovich_idle() {
    # Старый обработчик ещё не участвует в файловой блокировке. Смотрим только ready,
    # без открытия вкладки, без чтения магазина и без требования уже новой ревизии.
    if ! flock -n .runtime/browser.lock true; then
        timeout 10 .runtime/venv/bin/python -m scripts.check_petrovich_moscow --idle >/dev/null ||
            petrovich_defer "браузер занят или не подтвердил готовность"
    fi
}

petrovich_release() {
    trap - EXIT
    exec 9>&-
    if [[ -n ${PETROVICH_DB_PID:-} ]]; then
        # EOF закрывает сеанс и откатывает транзакцию первой установки без изменения данных.
        local fd=${PETROVICH_DB[1]} pid=$PETROVICH_DB_PID
        exec {fd}>&-
        wait "$pid" || :
    fi
}

petrovich_expect() {
    local result
    [[ -n ${PETROVICH_DB_PID:-} ]] &&
        IFS= read -r -t 15 result <&"${PETROVICH_DB[0]}" &&
        [[ $result == guarded ]] ||
        petrovich_defer "есть задание, занята серия или недоступна проверка PostgreSQL"
}

petrovich_verify() {
    if [[ -n ${petrovich_parent_db:-} ]]; then
        # Подоболочка установки внутри up.sh. Дескрипторы psql остаются у родителя.
        kill -0 "$petrovich_parent_db" || petrovich_defer "потерян сеанс PostgreSQL"
        petrovich_idle
        return
    fi
    [[ -n ${PETROVICH_DB_PID:-} ]] &&
        printf '%s\n' "SELECT 'guarded';" >&"${PETROVICH_DB[1]}" ||
        petrovich_defer "потерян сеанс PostgreSQL"
    petrovich_expect
    petrovich_idle
}

petrovich_acquire() {
    local id running legacy=false
    mkdir -p .runtime
    petrovich_idle
    running=$(bash scripts/compose.sh ps -q procurement-api procurement-worker)
    for id in $running; do
        if ! docker exec "$id" grep -q 'procurement:listing:deployment:petrovich' /app/app/infrastructure/database/jobs.py; then
            legacy=true
        fi
    done
    coproc PETROVICH_DB {
        exec bash scripts/compose.sh exec -T postgres sh -c '
            exec psql -X -qAt -v ON_ERROR_STOP=1 -v legacy="$1" -U "$POSTGRES_USER" -d "$POSTGRES_DB"
        ' sh "$legacy"
    }
    trap petrovich_release EXIT
    cat app/infrastructure/database/petrovich_deploy.sql >&"${PETROVICH_DB[1]}"
    petrovich_expect
    # Сначала исключаем задание в БД. Иначе при самом открытии рабочей сессии
    # можно было бы отказать уже запущенному заданию даже при отложенном деплое.
    exec 9>>.runtime/petrovich-deploy.lock
    flock -n 9 || petrovich_defer "идёт обход или другое развёртывание"
    petrovich_idle
}
