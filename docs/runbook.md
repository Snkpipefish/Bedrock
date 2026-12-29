# Runbook — incident playbook

Stub. Utfylles gradvis etter hvert som pipelinen tas i bruk og incidents dukker opp.

## Generelle prinsipper

1. **Først: sjekk STATE.md og logger.** Ofte er det åpenbart hva som feilet.
2. **Ikke force-push til main.** Heller revert-commit med forklaring.
3. **Er du i tvil, stopp boten.** Det stopper nye trades mens du undersøker. Se «Stoppe boten».

## Vanlige scenarioer

### Pipeline hopper over én kjøring

Sjekk:
- `bash ~/bedrock/scripts/session_health.sh` — jobber som har feilet, og dagens sjekk
- `systemctl --user list-timers 'bedrock-*'` — når jobbene sist kjørte
- `journalctl --user -u bedrock-<jobb>.service -n 50` — loggen til én jobb

Noen jobber kjører som systemtjenester og er merket «(system)» i sjekken. For dem
utelates `--user`.

Sjekken er rød til jobben har lyktes gjennom systemd. Start den på nytt når
feilen er rettet, og lag så en ny rapport:

```bash
systemctl --user start bedrock-<jobb>.service
sudo systemctl start bedrock-monitor.service
```

### Signal_server svarer ikke

```bash
systemctl status bedrock-server.service
journalctl -u bedrock-server -n 100
```

Typisk årsak: port 5100 i bruk av noe annet.

### Bot har mistet forbindelse til cTrader

```bash
journalctl --user -u bedrock-bot --since "1 hour ago" | grep -i "tilkobl\|frakobl\|watchdog"
```

Auto-reconnect håndterer de fleste tilfeller. Hvis ikke: restart service.

### Git-push feiler kontinuerlig

Vanlige årsaker:
- CA-cert-problemer: `sudo apt install --reinstall ca-certificates`
- Non-fast-forward: en annen process pushet først. Rebase og prøv igjen.
- Credentials utløpt: refresh GitHub-token.

### Stoppe boten

```bash
systemctl --user stop bedrock-bot
```

Åpne posisjoner blir stående med stoppen og målet megleren har. Boten flytter dem
ikke mens den er stoppet. Skal en posisjon lukkes, må det gjøres i cTrader.

Start den igjen:

```bash
systemctl --user start bedrock-bot
```

Det finnes ingen `bedrock kill`-kommando, og boten ser ikke det som legges inn
med `POST /kill` på serveren.

## Rollback til forrige fase-tag

```bash
git checkout main
git log --oneline -20                # finn siste gode commit eller tag
git revert <problemcommit>           # trygt — ingen historie-endring
git push
```

Eventuelt checkout tidligere tag for testing:
```bash
git checkout v0.1.0-fase-1
# inspiser, test — IKKE commit her
git checkout main
```
