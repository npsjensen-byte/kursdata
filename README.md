# kursdata

Offentlige dagskurser til Nis' Drive-portefølje (paper trading, aldrig rigtige handler).

- `kurser/nasdaq50.json` – top-50 i Nasdaq-100 efter markedsværdi + QQQ: 60 dages ujusterede
  OHLCV, RSI(14) (Wilder), højeste luk de forrige 20 dage og gårsdagens volumen. Opdateres af
  `.github/workflows/kurser.yml` efter lukketid i USA (og en reserve om morgenen).
- `drive_portefolje.py` – fører porteføljen frem dag for dag ud fra kursfilen (kun standardbiblioteket).
  Workflowet kører det lige efter kurs-eksporten.
- `portefolje/trade-agent-portfolio.json` – porteføljens tilstand (sandheden). `portefolje/rapport.txt` –
  rapport fra seneste kørsel med nye handelsdage. Den planlagte Claude-kørsel "Trade agent (morgen)"
  kopierer filen til Google Drive-mappen "Trade Agent", så dashboardet kan læse den.

- `kurser/global.json` – globalt univers til mobilsiden "Trade Agent Nordnet" (ca. 170 aktier):
  top-50 i Nasdaq-100 + listen i `univers_global.json` (USA, Norden, Europa, Kina/Asien via
  USA-noterede ADR'er, Nis' egne beholdninger), regionale benchmarks og valutakurser til DKK.
  40 dages rækker som arrays (kolonner i `cols`), kurser i lokal valuta (`c`, London i GBp).
  Skrives af `global_export.py`; fejler den, kører papirporteføljen uberørt videre.

```
python3 drive_portefolje.py PORTEFØLJE.json kurser/nasdaq50.json UD.json
```

Regler: signal ved lukning (breakout over 20-dages high med stigende volumen, eller RSI krydser
op gennem 30), køb ved næste åbning, stop -2 %, mål +4 %, salg ved RSI > 70. Maks 5 positioner.

- `signaltest.py` – Signaltest: papirhandel med fiktive 100.000 kr på de samme signaler, som
  mobilsiden viser (højst 2 nye om dagen, 5 åbne, limit = luk, stop −2 %, mål +4 %, RSI > 70 og
  20-dages tidsstop sælger ved næste åbning, 0,25 % omkostning pr. handel). Et signal købes kun, hvis
  det var klar i datafilen før børsen åbnede på købsdagen (`ready_utc`); ellers springes det over. Workflowet kører det
  efter `global_export.py`. `signaltest/state.json` er sandheden, `signaltest/rapport.txt` er
  seneste kørsel. Den planlagte Claude-kørsel "Signaltest" kopierer filen til siden "Signaltest"
  og sætter nyhedsmærker; den kører aldrig kode herfra.
