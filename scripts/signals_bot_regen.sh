#!/usr/bin/env bash
# Debounced wrapper rundt `bedrock signals-all --bot-only --output data/signals_bot.json`.
#
# Brukes som ExecStartPost på 26 bedrock-fetch-*-services. Når mange fetch-services
# fyrer parallelt (typisk på boot med Persistent=true etter helg, der 20+ missed
# timer-runs fyrer samtidig), unngår vi å spawn 25 parallelle `signals-all`-prosesser
# som hver bruker ~6% CPU. Total CPU-storm på boot: ~100% i flere minutter.
#
# Pattern: dirty-bit + non-blocking flock + while-loop.
#   1. Touch dirty-bit (signaliserer at det er ny data å reflektere).
#   2. Forsøk non-blocking flock. Hvis en annen invocation holder låsen, exit 0
#      (den holderen vil dekke oss — dirty-bit garanterer at den re-kjører).
#   3. Hvis lås acquired: while dirty exists, fjern dirty, sleep 5s (coalesce),
#      kjør signals-all. Repeter hvis dirty kom tilbake under kjøringen.
#
# Boot-storm-effekt: 26 fetch-ExecStartPost → 2 signals-all-runs (ikke 26).
# Normal drift: én fetcher fyrer → 1 signals-all etter 5s debounce.
#
# Feed-arkiv: etter hver vellykket signals-all lagres en gzip-kopi av feeden i
# data/_meta/feed_archive/ (scripts/archive_bot_feed.py), slik at vi i ettertid
# kan se hva boten fikk. Arkiveringen skal aldri kunne felle eller forsinke
# regenereringen: den er tidsavgrenset, og feil svelges med én logglinje.
#
# Feeden arkiveres også rett FØR signals-all. En manuell
# `bedrock signals-all --bot-only` skriver feeden uten å gå via dette skriptet.
# Boten handler på den versjonen til neste regen, og uten kallet før ville den
# blitt overskrevet uten spor. Kallet er stille når feeden allerede er
# arkivert, så det vanlige er fortsatt én arkivlinje per regen.
# bedrock-signals-all.service (03:30) går via dette skriptet og dermed under
# låsen. Ett hull står igjen: skrives feeden for hånd mens signals-all her
# regner (30–60 s), og den så overskrives, fanges den ikke.
#
# Skyggefeed: når den ekte feeden er ferdig, lages den samme feeden med andre
# dagsbarer ved siden av (scripts/shadow_bot_feed.py, config/price_bars.yaml).
# Boten leser den aldri. Den kjøres sist, etter at låsen er sluppet, med egen
# lås, lav prioritet og tidsgrense. Slik kan den verken felle eller forsinke en
# regenerering av den ekte.
set -euo pipefail

LOCK="/tmp/bedrock-signals-bot-regen.lock"
DIRTY="/tmp/bedrock-signals-bot-regen.dirty"
COALESCE_SECONDS=5
ARCHIVE_TIMEOUT_SECONDS=10
ARCHIVE_KILL_AFTER_SECONDS=2
SHADOW_LOCK="/tmp/bedrock-shadow-bot-feed.lock"
SHADOW_TIMEOUT_SECONDS=300
SHADOW_KILL_AFTER_SECONDS=5

REPO="/home/pc/bedrock"
BEDROCK_BIN="$REPO/.venv/bin/bedrock"
PYTHON_BIN="$REPO/.venv/bin/python"
ARCHIVE_SCRIPT="$REPO/scripts/archive_bot_feed.py"
SHADOW_SCRIPT="$REPO/scripts/shadow_bot_feed.py"
OUTPUT="data/signals_bot.json"

# Kalles som `archive_feed || true` etter signals-all og som
# `archive_feed --before-regen || true` før. Høyst én logglinje per kall:
# arkivskriptets egen, eller siste linje av det som gikk galt (exit 124 =
# tidsavbrudd). Kallet før er stille når det ikke er noe å fange.
archive_feed() {
    local out rc=0 stage=""
    if [[ "${1:-}" == "--before-regen" ]]; then
        stage=" før regen"
    fi
    out=$(timeout -k "$ARCHIVE_KILL_AFTER_SECONDS" "$ARCHIVE_TIMEOUT_SECONDS" \
        "$PYTHON_BIN" "$ARCHIVE_SCRIPT" --source "$OUTPUT" "$@" 2>&1) || rc=$?
    if [[ "$rc" -ne 0 ]]; then
        out="[signals_bot_regen] arkivering av feeden${stage} feilet (exit $rc, ignorert): ${out##*$'\n'}"
    fi
    if [[ -n "$out" ]]; then
        printf '%s\n' "$out"
    fi
}

# Høyst én logglinje: skriptets siste, eller siste linje av det som gikk galt.
shadow_feed() {
    local out rc=0
    out=$(nice -n 10 timeout -k "$SHADOW_KILL_AFTER_SECONDS" "$SHADOW_TIMEOUT_SECONDS" \
        "$PYTHON_BIN" "$SHADOW_SCRIPT" 2>&1) || rc=$?
    out="${out##*$'\n'}"
    if [[ "$rc" -ne 0 ]]; then
        out="[signals_bot_regen] skyggefeeden feilet (exit $rc, ignorert): $out"
    fi
    if [[ -n "$out" ]]; then
        printf '%s\n' "$out"
    fi
}

touch "$DIRTY"

exec 9>"$LOCK"
if ! flock -n 9; then
    exit 0
fi

cd "$REPO"
while [[ -f "$DIRTY" ]]; do
    rm -f "$DIRTY"
    sleep "$COALESCE_SECONDS"
    # Fang det en annen skriver har lagt igjen, før signals-all overskriver det.
    archive_feed --before-regen || true
    "$BEDROCK_BIN" signals-all --bot-only --output "$OUTPUT"
    archive_feed || true
done

exec 9>&-
if exec 8>"$SHADOW_LOCK" && flock -n 8; then
    shadow_feed || true
fi
