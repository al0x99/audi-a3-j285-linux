#!/usr/bin/env bash
# One KVM run of the original cluster with the simulated head unit, plus pictures of the dashboard page.
#   lab/phone/evidence.sh NAME SECONDS SCENARIO OUTPUT SHOT_SECONDS... [-- run.py options]
# The shot seconds count like the scenario, from the ready original cluster. Without shots only the run is made.
# A run without a picture after A3_FIRST_S, 45 s, is stopped and repeated as the next free name, NAME+1 and NAME+2.
set -uo pipefail
cd "$(dirname "$0")/../.."
name=$1 seconds=$2 scenario=$3 out=$4; shift 4
shots=(); while (( $# )) && [[ $1 != -- ]]; do shots+=("$1"); shift; done; shift || true
venv=.local-mmi/linux/venv/bin/python
mkdir -p "$out"
first=${A3_FIRST_S:-45}                    # A busy host needs more
number=${name#L}
# The original HMI sometimes refuses to start under KVM, with and without this head unit. Try three times.
for attempt in 0 1 2; do
    run=L$((10#$number + attempt))
    rm -f .local-mmi/linux/live/current.json
    lab/quick "$run" kvm "$seconds" "Il quadro originale accetta immagini e contesti di un'unità centrale simulata" \
        "L127, contesti con il P3853" "Unità centrale simulata, telefono sintetico" \
        --rcs-thread --pirq-exclusive --uart-gsi --phone "$scenario" "$@" >"$out/$run.log" 2>&1 &
    bench=$!
    limit=$((SECONDS + first))
    until [[ -f .local-mmi/linux/live/current.json ]] || (( SECONDS > limit )) || ! kill -0 $bench 2>/dev/null; do sleep .2; done
    if [[ -f .local-mmi/linux/live/current.json ]]; then
        if (( ${#shots[@]} )); then
            $venv -B lab/phone/shots.py http://127.0.0.1:3858/ "$out" --wait 60 --native "${shots[@]}" >"$out/shots.log" 2>&1
        fi
        wait $bench; status=$?
        cp .local-mmi/linux/runs/"$run"/{head-unit.log,kombi.json,phone-events.json,phone-streams.csv,report.txt} "$out"
        echo "$run shown on attempt $((attempt + 1)), exit $status"
        exit "$status"
    fi
    echo "$run: no original picture within $first s"
    pkill -TERM -P $bench || true             # Only the child of our own lab/quick
    wait $bench
done
exit 1
