# Flight Finder

Web app personale gratuita: aeroporti multipli o selezionati con cerchi sulla mappa, date esatte o intervalli, durata del soggiorno, confronto tra quotazioni A/R e biglietti singoli separati. Python 3.12; FastAPI; fast-flights 3.1.0; Leaflet 1.9.4; SQLite.

## Installazione e avvio da checkout pulito
Il progetto utilizza Python 3.12 in un ambiente virtuale locale `.venv`. Se `.venv` manca, `start.ps1` termina con codice `1` e stampa i comandi di installazione.

Con `uv` (consigliato su sistemi dove Python globale è una versione diversa):
```powershell
uv venv --python 3.12 .venv
uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt
```

In alternativa con `py` launcher (Python 3.12 installato):
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Avvio da questa cartella:
```powershell
powershell -ExecutionPolicy Bypass -File .\start.ps1
```
Aprire http://localhost:8010. Sul telefono usare `http://IP-DEL-PC:8010` nella stessa rete domestica, con PC acceso. Il server ascolta sulla rete locale senza autenticazione: non esporlo direttamente a Internet.

## Come cercare
Inserire codici IATA separati da virgole oppure cercare un aeroporto per città/nome. La selezione sulla mappa usa il gruppo Partenza o Destinazione: clic per creare un cerchio, trascinamento del centro e cursore per il raggio; i due gruppi mantengono cerchi distinti. I codici restano modificabili per escludere aeroporti. Il catalogo locale `airports.json` (OurAirports) contiene aeroporti con servizio di linea dichiarato; `airport_timezones.json` mappa localmente i fusi IANA per tutti gli aeroporti del catalogo (8.199 codici IATA) senza dipendenze di rete.

Date uguali = partenza fissa. Un intervallo cerca ogni data inclusa; per A/R ogni durata tra minimo e massimo viene inclusa (la durata del soggiorno è validata solo per A/R, non per sola andata). Default 7 giorni, con scorciatoie per 7/30/90 giorni, 3–7 notti, adulto singolo economy EUR. Il ritorno può cadere dopo l'ultimo giorno dell'intervallo di partenza. Il pianificatore genera direttamente rotte e date distinte e si arresta esplicitamente alla 30.001ª chiave unica (limite massimo 30.000 richieste uniche; ad esempio 2 origini × 2 destinazioni × 90 date × 1–20 notti con entrambe le opzioni flessibili produce 7.996 richieste uniche e viene accettato). Nessun risultato viene tagliato silenziosamente.

Offerte progressive ordinate in modo stabile per prezzo e paginate, cache 30 minuti, cronologia SQLite, arresto e ripresa. Fino a 3 richieste in parallelo, con almeno 1 secondo tra gli avvii di rete globali. Le richieste identiche in corso condividono la cache; i blocchi della fonte sospendono il lavoro senza tentativi automatici. Lo stato della ricerca viene verificato subito prima dell'avvio effettivo della richiesta di rete (anche durante l'attesa del rate limiter): le richieste già avviate possono ancora terminare conservando i risultati e la UI continua ad aggiornare finché risultano richieste in volo (`in_flight > 0`). Riavviare il server marca come interrotte le ricerche attive. Blocchi e risposte non leggibili sospendono la ricerca anziché essere interpretati come assenza di voli.

## Prezzi, cronologia temporale e copertura
Fonte non ufficiale Google Flights tramite `fast-flights`, senza abbonamenti e senza chiavi API. Nessun servizio a pagamento e nessun prezzo simulato. La fonte può limitare le richieste o cambiare formato. Non si garantiscono prezzi minimi assoluti né tutti i voli del mercato.

- **Sola andata**: prezzo e tratte ricevuti dalla fonte.
- **Due biglietti separati**: somma di due offerte indipendenti compatibili con date/durata e aeroporti scelti. Arrivo dell'andata e partenza del ritorno sono confrontati su base temporale UTC comune usando `airport_timezones.json` e `zoneinfo` (+ `tzdata`), anche per aeroporti diversi (open-jaw/alternate) e cambi di fuso o ora legale (DST). Le coppie cronologicamente impossibili vengono escluse; se l'ordine temporale è incerto (aeroporto senza fuso nel catalogo locale o sovrapposizione su cambio DST), la coppia viene esclusa e l'API/UI segnalano la copertura parziale (`partial_coverage`, `uncertain_excluded`). Gli itinerari identici (stessi segmenti e date) sono deduplicati conservando il prezzo minore, anche per gli abbinamenti split.
- **A/R da**: quotazione totale restituita da Google per l'andata proposta e le date A/R richieste. Il ritorno non è ancora selezionato; dettagli e prezzo finale vanno confermati sul sito. Non viene inventato un orario di ritorno e non viene raddoppiato il prezzo dell'andata.

Bagagli, extra e condizioni non specificati sono da verificare. Niente pagamenti o prenotazioni nell'app. Non vengono costruite coincidenze autonome su biglietti separati. I link aprono la ricerca Google corrispondente: occorre selezionare e riconfermare l'offerta.

Mappa: tile OpenStreetMap online con attribuzione; evitare uso massivo. Libreria Leaflet servita localmente; dataset OurAirports salvato localmente.

## Architettura e prestazioni
- **SQLite normalizzato e migrazione transazionale versionata** (`PRAGMA user_version = 1`): tabelle separate `searches` (metadati, revisione), `search_tasks` (coda indicizzata per stato/indice), `search_offers` (offerte indicizzate per ricerca/rotta/data con chiavi canoniche separate dai segmenti JSON) e `cache`. Migrazione atomica da database legacy (`jobs`), preservando ID, parametri, cache, offerte e indici completati anche fuori ordine o senza elenco `completed` esplicito.
- **Worker a coda indicizzata**: risvegliato su evento da creazione, ripresa e completamento, con turnazione round-robin tra ricerche attive. Con ricerche concluse il worker inattivo non legge documenti storici; `GET /api/searches` legge solo i metadati.
- **Indicizzazione compatta e materializzazione pigra**: conteggio, minimo, filtro diretti, deduplicazione e ordinamento stabile (a parità di prezzo) operano su chiavi compatte. La risposta legge avanzamento e offerte nella stessa transazione e carica i dettagli dei soli risultati della pagina. La cache conserva l'ultima revisione per ricerca e filtro.
- **UI resiliente**: parametri congelati per stima + creazione, uso dello stato effettivo del server dopo azioni, aggiornamento cronologia, polling attivo finché `status === 'running'` o `in_flight > 0`, ritentativo automatico dopo errori temporanei, scarto delle risposte asincrone obsolete.

## Verifiche e benchmark locali
Tutte le prove usano database temporanei in `.runtime/` e fonte simulata, senza accedere a Google Flights e senza toccare la persistenza reale (`searches.sqlite3`).

Comandi di verifica:
```powershell
.\.venv\Scripts\python.exe -m unittest -v test_engine test_performance test_source
node --check static/app.js
node tests/ui.test.cjs
.\.venv\Scripts\python.exe scripts/benchmark.py
```

Risultati locali su fonte simulata (non sono una promessa sui tempi della fonte live Google Flights; una ricerca fredda di default da 106 query mantiene il minimo globale di ~105 s prima dell'ultimo avvio per via dell'intervallo di 1 s tra richieste di rete):
- Suite Python: **67 test** (`test_engine`, `test_performance`, `test_source`) con data di riferimento controllata.
- Suite JavaScript: `node --check static/app.js` + **11 test UI** (`tests/ui.test.cjs`).
- Fixture 60.000 combinazioni (1.480 offerte): prima pagina in **~136 ms** in-process (**~86 ms** HTTP locale), picco memoria **10,77 MiB**, **≤ 30** risultati completi materializzati per pagina. Su 30 letture della stessa pagina con l'indice in cache, **p95 ~4,4 ms** in-process / **p95 ~12,3 ms** HTTP locale (obiettivo ≤ 100 ms).
- Creazione: default (106 task) **~18 ms**, flessibile 90 giorni (7.996 task) **~55 ms**. Cronologia di 20 ricerche (30 letture): **p95 ~4,3 ms**. Completamento simulato di 17 task: **~268 ms**.

## Risposte senza offerte e compatibilità Google Flights
Il parser (`flight_source.py`) decodifica direttamente i record dal payload `script.ds:1` di Google Flights: legge entrambi i gruppi (voli consigliati e altri voli), elimina i duplicati, ignora le singole righe senza prezzo (`Price unavailable`) senza bloccare le offerte valide della stessa risposta e gestisce l'assenza di campi opzionali (metadati compagnie/alleanze, emissioni CO2, tipo aeromobile). Riconosce inoltre le risposte valide senza offerte sia con suggerimenti per aeroporti vicini sia nelle varianti prive di suggerimenti (inclusi widget/flag opzionali come collegamenti ferroviari), completando la singola richiesta con zero offerte. Consenso, HTTP 403/429, errori espliciti di Google (`errorHasStatus: true`) e formati sconosciuti continuano a sospendere la ricerca con log diagnostico lato server.
