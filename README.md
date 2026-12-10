# Flight Finder

Web app personale gratuita per confrontare voli con aeroporti multipli, date flessibili e un budget massimo opzionale. Supporta quotazioni A/R e combinazioni di biglietti singoli separati. Usa Python 3.12, FastAPI, fast-flights 3.1.0, Leaflet 1.9.4 e SQLite.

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
Nei campi di partenza e destinazione, digitare una città, il nome di un aeroporto o il suo codice IATA e scegliere un suggerimento. Per aggiungere più aeroporti, separare i termini con una virgola. Si possono inserire direttamente anche i codici IATA.

Sulla mappa, scegliere il gruppo Partenza o Destinazione. Con **Cerchio**, toccare la mappa per posizionare il centro e usare il cursore per regolare il raggio. Con **Poligono**, posizionare almeno tre vertici e scegliere **Chiudi area**. Gli aeroporti contenuti nella forma compilano il campo del gruppo selezionato. Ogni gruppo mantiene la propria area e i codici restano modificabili. Il catalogo locale OurAirports contiene aeroporti con servizio di linea dichiarato. I fusi orari IANA sono in `airport_timezones.json`.

Il **Budget massimo** è facoltativo e si applica al prezzo totale in euro, compresa la somma dei biglietti separati. Le offerte entro il limite sono ordinate per prezzo e mostrate in pagine da cinque.

Date uguali = partenza fissa. Un intervallo cerca ogni data inclusa; per A/R ogni durata tra minimo e massimo viene inclusa (la durata del soggiorno è validata solo per A/R, non per sola andata). Default 7 giorni, con scorciatoie per 7/30/90 giorni, 3–7 notti, adulto singolo economy EUR. Il ritorno può cadere dopo l'ultimo giorno dell'intervallo di partenza. Per l’A/R partono in priorità la quotazione A/R e i due biglietti singoli per la prima rotta, alla prima data e con il soggiorno minimo. Il pianificatore genera direttamente rotte e date distinte e si arresta esplicitamente alla 30.001ª chiave unica (limite massimo 30.000 richieste uniche; ad esempio 2 origini × 2 destinazioni × 90 date × 1–20 notti con entrambe le opzioni flessibili produce 7.996 richieste uniche e viene accettato). Nessun risultato viene tagliato silenziosamente.

Offerte progressive ordinate in modo stabile per prezzo e paginate, cache 30 minuti, cronologia SQLite, arresto e ripresa. Fino a 6 richieste in parallelo, con almeno 1 secondo tra gli avvii di rete globali. Il worker recupera dalla cache fino a 32 richieste per transazione, anche quando tutti i posti di rete sono occupati. Le richieste identiche in corso condividono la cache. Se Google restituisce una pagina Flights incompleta o una risposta vuota, tutti gli avvii di rete attendono almeno 15 secondi e la richiesta viene ritentata una sola volta. Un secondo fallimento, una richiesta di consenso o un blocco esplicito sospendono la ricerca. Una pagina di verifica del traffico (anche con titolo `Verifying...`) impone almeno un minuto di attesa. Dopo una verifica o la ripresa di una ricerca bloccata gli avvii di rete sono distanziati di almeno 4 secondi per 15 minuti. Con **Riprendi** vengono eseguite solo le richieste rimanenti. Lo stato della ricerca viene verificato subito prima dell'avvio effettivo della richiesta di rete (anche durante l'attesa del rate limiter): le richieste già avviate possono ancora terminare conservando i risultati e la UI continua ad aggiornare finché risultano richieste in volo (`in_flight > 0`). Riavviare il server marca come interrotte le ricerche attive. Blocchi e risposte non leggibili sospendono la ricerca anziché essere interpretati come assenza di voli.

## Prezzi, cronologia temporale e copertura
Fonte non ufficiale Google Flights tramite `fast-flights`, senza abbonamenti e senza chiavi API. Nessun servizio a pagamento e nessun prezzo simulato. La fonte può limitare le richieste o cambiare formato. Non si garantiscono prezzi minimi assoluti né tutti i voli del mercato.

- **Sola andata**: prezzo e tratte ricevuti dalla fonte.
- **Due biglietti separati**: somma di due offerte indipendenti compatibili con date/durata e aeroporti scelti. Arrivo dell'andata e partenza del ritorno sono confrontati su base temporale UTC comune usando `airport_timezones.json` e `zoneinfo` (+ `tzdata`), anche per aeroporti diversi (open-jaw/alternate) e cambi di fuso o ora legale (DST). Le coppie cronologicamente impossibili vengono escluse; se l'ordine temporale è incerto (aeroporto senza fuso nel catalogo locale o sovrapposizione su cambio DST), la coppia viene esclusa e l'API/UI segnalano la copertura parziale (`partial_coverage`, `uncertain_excluded`). Gli itinerari identici (stessi segmenti e date) sono deduplicati conservando il prezzo minore, anche per gli abbinamenti split.
- **A/R da**: quotazione totale restituita da Google per l'andata proposta e le date A/R richieste. Il ritorno non è ancora selezionato; dettagli e prezzo finale vanno confermati sul sito. Non viene inventato un orario di ritorno e non viene raddoppiato il prezzo dell'andata.

Bagagli, extra e condizioni non specificati sono da verificare. Niente pagamenti o prenotazioni nell'app. Non vengono costruite coincidenze autonome su biglietti separati. I link aprono la ricerca Google corrispondente: occorre selezionare e riconfermare l'offerta.

La mappa vettoriale usa confini, fiumi e città di [Natural Earth](https://www.naturalearthdata.com/), in pubblico dominio. La cartografia, Leaflet e il catalogo OurAirports sono serviti localmente. Bricolage Grotesque e DM Sans sono distribuiti con le licenze incluse in `static/fonts/`.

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
- Ricerca da 106 richieste, mediana di tre esecuzioni con fonte simulata (latenza 250 ms, avvii distanziati di 40 ms per la prova): da **11,0 a 5,5 s** a cache vuota e da **3,35 s a 23 ms** con un’offerta già in cache per richiesta.
- Suite Python: **76 test** (`test_engine`, `test_performance`, `test_source`) con data di riferimento controllata.
- Suite JavaScript: **13 test** in `tests/ui.test.cjs`.
- Fixture di 60.000 combinazioni (1.480 offerte): prima pagina in **~88 ms** in-process (**~56 ms** HTTP locale), picco memoria **10,77 MiB** e fino a **5** risultati completi materializzati per pagina. Su 30 letture della stessa pagina con l’indice in cache, p95 di **~2,8 ms** in-process e **~24 ms** via HTTP locale.
- Creazione con 106 richieste di default in **~11 ms** e con 7.996 richieste su 90 giorni in **~52 ms**. Cronologia di 20 ricerche (30 letture) con p95 di **~2,8 ms**. Completamento simulato di 17 richieste in **~265 ms**.

## Risposte senza offerte e compatibilità Google Flights
Il parser (`flight_source.py`) decodifica direttamente i record dal payload `script.ds:1` di Google Flights: legge entrambi i gruppi (voli consigliati e altri voli), elimina i duplicati, ignora le singole righe senza prezzo (`Price unavailable`) senza bloccare le offerte valide della stessa risposta e gestisce l'assenza di campi opzionali (metadati compagnie/alleanze, emissioni CO2, tipo aeromobile). Riconosce inoltre le risposte valide senza offerte sia con suggerimenti per aeroporti vicini sia nelle varianti prive di suggerimenti (inclusi widget/flag opzionali come collegamenti ferroviari), completando la singola richiesta con zero offerte. Consenso, HTTP 403/429, errori espliciti di Google (`errorHasStatus: true`) e formati sconosciuti continuano a sospendere la ricerca con log diagnostico lato server.
