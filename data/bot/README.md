# data/bot/ — bedrock-bot runtime-state

Filer i denne mappen er **ikke** kildekontrollert (se .gitignore).
De persisteres lokalt for review og resilience over restart.

## Filer

| Fil | Innhold | Skriver |
|---|---|---|
| `signal_log.json` | Alle handler, åpne og lukkede: `{"entries": [...]}`, sist åpnet først | `EntryEngine` når de åpnes, `ExitEngine` når de lukkes |
| `daily_loss_state.json` | `{date, daily_loss}` for daglig PnL-rollover | `SafetyMonitor` |
| `agri_symbol_info.json` | cTrader symbol-id mapping (cache, regen ved bot-restart) | `bot/instruments.py` |

## Review-syklus

Plan: månedlig review av `signal_log.json` for hit-rate per
(instrument, horisont, grade) på demo-konto. Loggen bygger seg
opp uavhengig — ingen retention-script trengs i 12.9-vinduet.

Ikke tøm eller roter den. Boten leser den når den starter, for å finne
stoppen til åpne posisjoner og nivåene den har tapt på. `bedrock-backup-tradelog`
tar en kopi hver natt.
