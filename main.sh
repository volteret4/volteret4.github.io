#!/usr/bin/env bash

python="${HOME}/.local/share/venvs/rym_lastfm/bin/python3"

run_years_back() {
    local script="$1"
    shift
    for y in "$@"; do
        "$python" "$script" --years-back "$y"
    done
    "$python" html_index.py
    gtd
}

run_yearly() {
    for y in $(seq 1 18); do
        "$python" html_temporal.py yearly --years-ago "$y"
    done
    "$python" html_index.py
    gtd
}

run_monthly() {
    for year in $(seq 2025 -1 2007); do
        for month in $(seq -w 12 -1 1); do
            "$python" html_temporal.py monthly --month "$month" --year "$year"
        done
    done
    "$python" html_index.py
    gtd
}

run_weekly() {
    rm docs/weekly/esta-semana.html docs/weekly/semana-pasada.html docs/weekly/hace-dos-semanas.html docs/weekly/hace-tres-semanas.html
    for w in 0 1 2 3; do
        if [[ $w -eq 0 ]]; then
            "$python" html_temporal.py weekly
            mv docs/weekly/esta-semana.html docs/weekly/esta-semana-safe.html
        else
            "$python" html_temporal.py weekly --week-offset "$w"
            if [[ $w -eq 3 ]]; then
                mv docs/weekly/esta-semana.html docs/weekly/hace-tres-semanas.html
            elif [[ $w -eq 2 ]]; then
                mv docs/weekly/esta-semana.html docs/weekly/hace-dos-semanas.html
            elif [[ $w -eq 1 ]]; then
                mv docs/weekly/esta-semana.html docs/weekly/semana-pasada.html
            fi
        fi
    done
    mv docs/weekly/esta-semana-safe.html docs/weekly/esta-semana.html
    "$python" html_index.py
    gtd
}

run_singles() {
    "$python" html_singles.py
    "$python" html_index.py
    gtd
}

case "$1" in
    usuarios)
        run_years_back html_usuarios.py 1 5 10 15 18
        ;;
    grupo)
        run_years_back "html_grupo.py --no-json" 1 5 10 15 18
        ;;
    anuales)
        run_yearly
        ;;
    mensuales)
        run_monthly
        ;;
    semanales)
        run_weekly
        ;;
    singles)
        run_singles
        ;;
    todo)
        run_weekly ; run_monthly ; run_yearly ; run_years_back "html_grupo.py --no-json" 1 5 10 15 18 ; run_years_back html_usuarios.py 1 5 10 15 18 ; run_singles


        ;;
    *)
        echo "Uso: $0 {usuarios|grupo|anuales|mensuales|semanales|singles|todo}"
        exit 1
        ;;
esac
