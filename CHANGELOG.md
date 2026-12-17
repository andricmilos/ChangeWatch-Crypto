# Changelog

Sve značajne promene u projektu beleže se u ovom fajlu.

Format prati [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), a verzije
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Stop-loss i take-profit za virtuelnu poziciju: kad kupovna cena (bid) padne na stop-loss
  ili dostigne take-profit, cela pozicija se prodaje tržišno, tačno jednom, a otvoreni limit
  nalozi prodaje tog para se prvo otkazuju. Nivoi se menjaju u koloni „SL“/„TP“ tabele
  pozicija (uz udaljenost od trenutne cene u %), crtaju se na grafikonu para kao isprekidane
  linije, a izvršenje javlja obaveštenje „Stop-loss izvršen: BTC/EUR“
  (`PUT /api/paper/positions/{symbol}/exits`).

### Changed

- Pri pokretanju se postojećim tabelama dodaju nove kolone modela koje im nedostaju
  (`create_all` ne menja postojeće tabele).

## [0.3.0] – 2026-12-13

### Added

- Virtuelno trgovanje sa izmišljenim evrima po živim Binance cenama, na jednom zajedničkom
  nalogu; ništa se ne šalje berzi i svuda piše „VIRTUELNO“.
- Tržišni nalozi kupovine i prodaje sa pregledom pre potvrde, približnom naknadom i
  minimalnim iznosom naloga.
- Limit nalozi: „kupi kad cena padne na…“ i „prodaj kad dostigne…“. Novac (sa naknadom) ili
  količina se rezervišu dok se nalog ne izvrši ili ne otkaže, izvršenje je po limit ceni i
  tačno jednom, najviše 20 otvorenih naloga, a lista otvorenih naloga ima dugme „Otkaži“.
- Pozicije sa prosečnom nabavnom cenom, ostvareni i neostvareni dobitak/gubitak i vrednost
  naloga koja se osvežava uživo.
- Istorija trgovanja i grafikon vrednosti naloga (24h, 7 dana, sve).
- Izvršene virtuelne trgovine prikazane su na grafikonu para kao markeri „K“ i „P“, uz
  prekidač „Trgovanje“.
- Vraćanje virtuelnog naloga na početak, uz potvrdu; otvoreni limit nalozi se otkazuju.
- Podešavanja `PAPER_TRADING_ENABLED`, `PAPER_STARTING_BALANCE`, `PAPER_FEE_PERCENT` i
  `PAPER_MIN_ORDER_EUR`.

## [0.2.0] – 2026-12-09

### Added

- Kalkulator EUR ↔ kripto koji računa po trenutnoj ceni.
- Kalkulator „šta da sam uložio“ koji pokazuje koliko bi danas vredelo ranije ulaganje.
- Tabela tržišta prikazuje promenu za 1h i 4h, a kolone se mogu sortirati.
- Tabela tržišta prikazuje bid, ask i spread.
- Klik na cenu u tabeli kopira je u clipboard.
- Prečice na tastaturi: `/` za pretragu, `Esc` za brisanje pretrage, `1`–`4` za interval
  grafikona, `←`/`→` za prethodni/sledeći par i `?` za spisak prečica.
- Beleške na grafikonu: dodavanje, izmena i brisanje, prikazane kao markeri na sveći.
- Okinuti alerti prikazani su kao markeri na grafikonu.
- Izvoz sveća, beleški i alerta u CSV.
- Živa knjiga naloga izabranog para sa 10 najboljih nivoa kupovine i prodaje, spread-om i
  odnosom kupaca i prodavaca.
- Oznake (tagovi) u boji i kratka beleška po paru, sa filtriranjem tabele po oznaci.
- Posebna stranica za svaki par (`/pair/BTCEUR`) sa cenom, statistikom za 24h i 7 dana,
  grafikonom, knjigom naloga, alertima, oznakama i beleškama.
- Prikaz relativnog vremena od poslednjeg ažuriranja cene.
- Favicon pokazuje stanje veze sa serverom.
- Izabrani par i interval grafikona čuvaju se u adresi stranice.
- Poruka kada filteri sakriju sve parove.
- Baner „dostupna je nova verzija“ posle ponovnog povezivanja, ako je server u međuvremenu
  ažuriran.
- Kada WebSocket ka Binance-u ne radi, cene se privremeno preuzimaju preko REST API-ja.
- Odmah ponovno povezivanje kada Binance najavi gašenje servera.
- Jasna poruka u logu i u `/api/status` kada Binance blokira region servera (HTTP 451).
- Endpoint `/api/status` sa dijagnostikom rada servera, uključujući stanje redova događaja.
- `/health` prikazuje verziju aplikacije.
- Javni API je dokumentovan u OpenAPI-ju na `/docs`.
- Server se može pokrenuti sa `python -m app`.
- Logovanje i merenje trajanja HTTP zahteva.
- Pregled podešavanja (bez tajni) ispisuje se u log pri pokretanju.
- API odgovori veći od 1 KB šalju se kompresovani (gzip).
- Nepostojeće API putanje vraćaju dosledan JSON odgovor za 404/405, a stranice lepu HTML
  stranicu 404.

### Changed

- Parovi na tržištu su u evrima (EUR) umesto u USDT.
- Cene i količine se prikazuju sa onoliko decimala koliko Binance koristi za taj par.
- Događaji sa tržišta stižu do browsera, baze i alerta preko zasebnog reda za svakog, pa spor
  upis u bazu više ne usporava cene na ekranu.
- SQLite radi u WAL režimu, a stare sveće se automatski brišu.
- Odgovori sa živim podacima se ne keširaju u browseru.
- Isticanje promena poštuje podešavanje „smanji pokrete“ (reduced motion).

### Fixed

- Lista alerta na dashboard-u se ponovo prikazuje (nedostajao je šablon).
- Neispravna Binance poruka sa promenom za 1h/4h više ne obara obradu podataka.

## [0.1.0] – 2026-10-16

### Added

- Žive cene kriptovaluta sa Binance-a, uz automatsko ponovno povezivanje.
- Podešavanja aplikacije iz `.env` fajla.
- REST endpointi za tržišta, sa prihvatanjem različitih zapisa simbola (npr. `btcusdt`,
  `BTC-USDT`).
- WebSocket `/ws/market` koji browseru šalje trenutno stanje i zatim žive promene.
- Dashboard u realnom vremenu sa pretragom i oznakom zastarelih podataka.
- Istorijske sveće sa čuvanjem 1-minutnih sveća u SQLite bazi.
- Interaktivni grafikon sveća sa živim ažuriranjem.
- Watchlist sa zvezdicom, sačuvan u bazi.
- Jednokratni cenovni alerti sa obaveštenjem uživo.
- Ograničenje broja zahteva, aktivnih alerta i WebSocket veza.
- Razumljive poruke o greškama bez otkrivanja internih detalja.
- `/health` prikazuje stanje veze sa Binance-om.

[0.2.0]: https://github.com/andricmilos/ChangeWatch-Crypto/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/andricmilos/ChangeWatch-Crypto/releases/tag/v0.1.0
