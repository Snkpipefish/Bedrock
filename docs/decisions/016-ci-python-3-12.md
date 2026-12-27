# ADR-016: GitHub tester på Python 3.12, som boten bruker

Dato: 2026-12-27
Status: accepted
Fase: drift
Erstatter: CI-versjonen i ADR-004. Minsteversjonen der (3.10) gjelder fortsatt.

## Kontekst

ADR-004 satte Python 3.10 både som minsteversjon og som versjon på GitHub.
Begrunnelsen var at GitHub skal teste på det samme som maskinen bruker, og
den hadde da 3.10.

11. mai 2026 ble `.venv` bygget på nytt med 3.12, fordi en oppgradering av
operativsystemet hadde fjernet 3.10. Boten, serveren og henterne kjører der.
GitHub ble stående på 3.10. pandas 3 krever minst Python 3.11, så GitHub
testet med pandas 2.3.3 mens boten kjørte 3.0.2. En feil som bare viser seg
med botens versjoner, ville ikke blitt fanget opp på GitHub.

## Beslutning

`.github/workflows/ci.yml` installerer Python 3.12. Bytter `.venv` på
maskinen versjon, skal arbeidsflyten følge med.

`requires-python`, `target-version` for ruff og `pythonVersion` for pyright
står fortsatt på 3.10.

## Konsekvenser

Positive:
- GitHub tester på samme Python-versjon og samme hovedversjon av pandas som
  boten bruker.

Negative:
- Ingenting tester lenger at koden faktisk kjører på 3.10. Ruff stopper
  fortsatt nyere syntaks, men ikke nyere bibliotek-kall som `datetime.UTC`.

Nøytrale:
- Repoet har ingen låsfil. GitHub henter derfor nyeste 3.12 og nyeste pakker,
  mens maskinen har 3.12.3 og de pakkene som er installert der.

## Alternativer vurdert

- **Teste på både 3.10 og 3.12:** gir en ekstra kjøring per push for en
  versjon ingenting kjører på.
- **Heve minsteversjonen til 3.12 samtidig:** ikke nødvendig for å teste med
  botens versjoner. Med dagens ruff-regler krever det ingen endringer i koden,
  så det kan gjøres senere.

## Referanser

- ADR-004: Python 3.10 som minimum-versjon
- STATE.md: 2026-05-11 (venv rebygget) og 2026-12-27
