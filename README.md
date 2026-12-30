# Flight Finder

Web app personale gratuita per confrontare voli con aeroporti multipli, date flessibili e un budget massimo opzionale. Supporta quotazioni A/R e combinazioni di biglietti singoli separati. Usa Python 3.12, FastAPI, fast-flights 3.1.0, Leaflet 1.9.4 e SQLite.

## App Android

L'APK per Android 8 o successivi, con Android System WebView aggiornato, si trova in `dist/Flight-Finder-Android.apk` dopo la compilazione. Trasferiscilo sul telefono e aprilo per installarlo. Al primo avvio, in **Collega Flight Finder** inserisci l'indirizzo del server. Per cambiarlo in seguito, vai in **Salvati → Impostazioni server**.

Con PC e telefono sulla stessa rete Wi-Fi, avvia Flight Finder con `start.ps1` e usa `http://IP-DEL-PC:8010`. Puoi trovare l'indirizzo IPv4 del PC con `ipconfig`. Con Docker, abilita l'accesso dalla LAN come descritto sotto e usa la porta 8011. L'emulatore Android raggiunge il PC tramite `http://10.0.2.2:8010`. Il server è privo di autenticazione e va tenuto sulla rete privata.

**Salva ricerca** conserva i criteri del modulo e **Salva volo** conserva il prezzo rilevato, l'itinerario e i link di un risultato. Entrambi sono consultabili in **Salvati**, anche con il server spento. Per trovare voli e aggiornare prezzi serve il server.

Per ricompilare, usa JDK 17 e Android SDK Platform 36, con `JAVA_HOME` e `ANDROID_HOME` configurati. Dalla radice del progetto esegui:

```powershell
.\android\gradlew.bat -p android :app:assembleRelease
if ($LASTEXITCODE -ne 0) { throw 'Compilazione Android non riuscita.' }
New-Item -ItemType Directory -Force dist | Out-Null
Copy-Item android\app\build\outputs\apk\release\app-release.apk dist\Flight-Finder-Android.apk
```

Il pacchetto è firmato con la chiave di sviluppo locale per l'installazione diretta.

## Avvio con Docker Desktop su Windows

1. Apri Docker Desktop in modalità container Linux e attendi che il motore sia pronto.
2. Apri PowerShell nella cartella che contiene `compose.yaml` ed esegui il comando seguente al primo avvio e dopo ogni aggiornamento del codice.

```powershell
docker compose up -d --build --wait
```

Apri [Flight Finder su Docker](http://localhost:8011). La porta 8011 permette di usare contemporaneamente la versione Python locale sulla 8010. In Docker Desktop, sotto **Containers → flight-finder**, puoi fermare e riavviare il servizio **web** con **Stop** e **Start**. Se il servizio era in esecuzione, riparte al successivo avvio di Docker Desktop. Per diagnosticare problemi apri **Logs** nel container oppure esegui `docker compose logs --tail 100 web`.

Docker salva cronologia e cache in `/data/searches.sqlite3` sul volume `flight-finder_data`. Al primo avvio la cronologia Docker è vuota. L'avvio con `start.ps1` usa un database separato nella cartella del progetto. Il volume sopravvive agli aggiornamenti e a `docker compose down`. Il comando `docker compose down -v` elimina anche i dati del volume.

Per impostazione predefinita il sito è accessibile solo dal PC. Per usarlo anche dal telefono sulla stessa rete domestica, crea un file `.env` accanto a `compose.yaml` con `FLIGHT_FINDER_HOST=0.0.0.0`, poi esegui `docker compose up -d --wait` e apri `http://IP-DEL-PC:8011`. L'app è priva di autenticazione, quindi limita l'accesso alla rete privata. Per cambiare porta aggiungi al file `.env` la riga `FLIGHT_FINDER_PORT=8012`, riesegui lo stesso comando e usa la nuova porta nell'indirizzo.

## Installazione e avvio con Python su Windows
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
Nei campi di partenza e destinazione si possono inserire città, Paesi o codici IATA, separati da virgole. **Milano** include Malpensa (MXP), Linate (LIN) e Bergamo Orio al Serio (BGY). **Spagna** include tutti gli aeroporti spagnoli del catalogo. Con **Milano, VCE** si aggiunge Venezia Marco Polo. Ogni aeroporto viene contato una volta sola.

Si può scrivere il nome completo oppure scegliere **Tutti gli aeroporti** dai suggerimenti. Per limitare la ricerca a un singolo scalo, selezionarlo dall’elenco o digitarne il codice IATA. Se il nome della città è ambiguo, scegliere la voce desiderata dall’elenco. Per le ricerche estese conviene controllare la stima delle richieste prima di avviare la ricerca.

La mappa si apre in modalità **Esplora**. Per regolare lo zoom, scorri con la rotellina o il trackpad sopra il punto da ingrandire oppure usa i pulsanti + e −. Per compilare un campo dalla mappa, scegliere Partenza o Destinazione e attivare **Cerchio** o **Poligono**. Con **Cerchio**, toccare la mappa per posizionare il centro e usare il cursore per regolare il raggio. Con **Poligono**, posizionare almeno tre vertici e scegliere **Chiudi area**. Ogni gruppo mantiene la propria area e i codici restano modificabili. Il catalogo locale OurAirports contiene aeroporti con servizio di linea dichiarato. I fusi orari IANA sono in `airport_timezones.json`.

Il **Budget massimo** è facoltativo e si applica al prezzo totale in euro, compresa la somma dei biglietti separati. Le offerte entro il limite sono ordinate per prezzo e mostrate in pagine da cinque.

**Trova voli** ricontrolla per impostazione predefinita i prezzi e le tratte che in passato non avevano voli. Per velocizzare una ricerca puoi selezionare **Usa anche prezzi salvati nelle ultime 6 ore**. Se la ricerca è già in corso e ci sono risposte recenti, **Usa prezzi salvati** controlla una volta la cache delle ultime sei ore. Mantiene la stessa ricerca, conserva le verifiche concluse e lascia terminare quelle in volo. Il numero mostrato prima del clic è una stima massima. Ogni offerta mostra quando è stato rilevato il prezzo. Per due biglietti separati viene mostrato l’orario della rilevazione meno recente.

**Aggiorna prezzi** avvia una nuova ricerca con i criteri dei risultati aperti, anche se hai modificato il modulo. Al termine mostra la variazione del prezzo minimo rispetto alla ricerca selezionata, se era completa. Il confronto rispetta il budget e il filtro dei voli diretti. Il volo più conveniente può cambiare. **Ricerche recenti** conserva le versioni precedenti con data e ora di avvio. **Riprendi** continua invece la ricerca esistente e conserva le verifiche già concluse.

Il modulo invia `refresh_prices: true` a `/api/estimate` e `/api/searches`. Due ricerche simultanee possono condividere una risposta ricevuta dopo l’avvio di entrambe. Per compatibilità, i client API che omettono il parametro mantengono la cache di sei ore.

Date uguali = partenza fissa. Un intervallo cerca ogni data inclusa; per A/R ogni durata tra minimo e massimo viene inclusa (la durata del soggiorno è validata solo per A/R, non per sola andata). Default 7 giorni, con scorciatoie per 7/30/90 giorni, 3–7 notti, adulto singolo economy EUR. Il ritorno può cadere dopo l'ultimo giorno dell'intervallo di partenza. Con **Ricerca rapida** (`split_only`) vengono pianificate e combinate soltanto le tratte singole di andata e ritorno (ad esempio 3 origini × 3 destinazioni × 10 date × 3–5 notti scende da 468 a 198 richieste), riducendo tempi e rischio di limitazioni quando non servono le quotazioni A/R separate delle compagnie tradizionali. Con la ricerca completa partono in priorità la prima quotazione A/R e i due biglietti singoli della prima rotta, seguiti da tutte le tratte singole distribuite per bisezione sull'intera finestra di date (così le combinazioni economiche emergono su tutto il calendario già nelle prime decine di richieste) e infine dalle quotazioni A/R ordinate dinamicamente a partire dalle rotte con tratte singole più economiche. Il pianificatore genera direttamente rotte e date distinte e si arresta esplicitamente alla 30.001ª chiave unica (limite massimo 30.000 richieste uniche; ad esempio 2 origini × 2 destinazioni × 90 date × 1–20 notti con entrambe le opzioni flessibili produce 7.996 richieste uniche, o 796 con Ricerca rapida). Nessun risultato viene tagliato silenziosamente.

Offerte progressive ordinate in modo stabile per prezzo e paginate, cache 6 ore, cronologia SQLite, arresto e ripresa. Il motore raggruppa automaticamente fino a 7 aeroporti di partenza × 7 di destinazione disgiunti (fino a 49 coppie rotta-data) in una singola chiamata nativa multi-aeroporto a Google Flights (`tfs` protobuf con scali multipli): una ricerca da 348 combinazioni (ad es. Milano → Bosnia ed Erzegovina su 7 giorni, 4–5 notti) scende così a sole 15–29 richieste HTTP effettive e restituisce i risultati in pochi secondi anziché in decine di minuti, riducendo drasticamente anche il rischio di blocchi anti-traffico. Fino a 4 richieste in parallelo su sessione HTTP/2 persistente con cookie jar (`SOCS=CAI` + cookie di sessione Google e `Referer`) per evitare handshake TLS ripetuti e ridurre le verifiche anti-traffico. Pacing adattivo a finestra mobile: intervallo base di 0,25 s (+ jitter positivo) per ricerche brevi/medie, che aumenta gradualmente sulle sequenze prolungate di ricerche consecutive per restare sotto le soglie di blocco della fonte. Il worker recupera dalla cache fino a 32 richieste per transazione, anche quando tutti i posti di rete sono occupati. Le richieste identiche in corso condividono la cache. Se Google restituisce una pagina Flights incompleta o una risposta vuota, la sessione HTTP viene rigenerata, tutti gli avvii di rete attendono almeno 15 secondi e la richiesta viene ritentata una sola volta. Un secondo fallimento, una richiesta di consenso o un blocco esplicito sospendono la ricerca. Una pagina di verifica del traffico (`Verifying...`, `/sorry/`, HTTP 403/429) impone almeno un minuto di attesa e attiva per 15 minuti il ritmo di recupero (inizialmente almeno 4 secondi tra avvii). Solo dopo una prima schermata di attesa senza interazione, dopo 6, 18 e 48 risposte valide il limite interno scende rispettivamente a 2 secondi, 1 secondo e al ritmo adattivo normale. Una nuova restrizione ripristina la prudenza iniziale. I blocchi espliciti e i tempi imposti dalla fonte restano invariati. Con **Riprendi** vengono eseguite solo le richieste rimanenti con stima del tempo residuo ricalcolata dal segmento attivo. Lo stato della ricerca viene verificato subito prima dell'avvio effettivo della richiesta di rete (anche durante l'attesa del rate limiter): le richieste già avviate possono ancora terminare conservando i risultati e la UI continua ad aggiornare finché risultano richieste in volo (`in_flight > 0`). Riavviare il server marca come interrotte le ricerche attive e ripulisce la cache scaduta. Blocchi e risposte non leggibili sospendono la ricerca anziché essere interpretati come assenza di voli.

## Prezzi, cronologia temporale e copertura
La ricerca automatica usa Google Flights tramite `fast-flights`. L’app è gratuita e funziona senza account, chiavi o abbonamenti. Le offerte già salvate restano consultabili.

Con **Riprendi** la ricerca automatica attende la fine della pausa, rispettando `Retry-After` se Google specifica un’attesa più lunga, e riparte dalle richieste pendenti.

- **Sola andata**: prezzo e tratte ricevuti dalla fonte.
- **Due biglietti separati**: somma di due offerte indipendenti compatibili con date/durata e aeroporti scelti. Arrivo dell'andata e partenza del ritorno sono confrontati su base temporale UTC comune usando `airport_timezones.json` e `zoneinfo` (+ `tzdata`), anche per aeroporti diversi (open-jaw/alternate) e cambi di fuso o ora legale (DST). Le coppie cronologicamente impossibili vengono escluse; se l'ordine temporale è incerto (aeroporto senza fuso nel catalogo locale o sovrapposizione su cambio DST), la coppia viene esclusa e l'API/UI segnalano la copertura parziale (`partial_coverage`, `uncertain_excluded`). Gli itinerari identici (stessi segmenti e date) sono deduplicati conservando il prezzo minore, anche per gli abbinamenti split.
- **A/R da**: quotazione totale restituita da Google per l'andata proposta e le date A/R richieste. Il ritorno va selezionato sul sito.

Bagagli, extra e condizioni non specificati sono da verificare. Niente pagamenti o prenotazioni nell'app. Non vengono costruite coincidenze autonome su biglietti separati. I link aprono la ricerca corrispondente su Google Flights, dove prezzi e disponibilità vanno verificati.

La mappa vettoriale usa confini, fiumi e città di [Natural Earth](https://www.naturalearthdata.com/), in pubblico dominio. La cartografia, Leaflet e il catalogo [OurAirports](https://ourairports.com/data/) sono serviti localmente. Il catalogo usa i codici ISO del Paese e della regione di OurAirports. Le città servite e i raggruppamenti metropolitani integrano i dati di [AirportMiles](https://github.com/tine-current/airport-codes) (CC0) con nomi italiani e associazioni locali in `static/app.js`. Bricolage Grotesque e DM Sans sono distribuiti con le licenze incluse in `static/fonts/`.

## Architettura e prestazioni
- **Verifica iniziale di Google Flights**. Se la prima risposta è una schermata di attesa senza richiesta di interazione, l’app attende 60 secondi e riprova una sola volta a ritmo ridotto. Una seconda verifica, un CAPTCHA o un’indicazione `Retry-After` sulla pagina di verifica richiedono la ripresa manuale. Il pulsante **Riprendi dopo la pausa** rispetta il tempo di attesa.
- **SQLite normalizzato e migrazione transazionale versionata** (`PRAGMA user_version = 3`): tabelle separate `searches` (metadati, revisione, contatore `http_requests`, codice/dettaglio blocco), `search_tasks` (coda indicizzata per stato `pending`/`done`/`superfluous`/`deferred`, esito e tentativi), `search_offers` (offerte indicizzate per ricerca/rotta/data con chiavi canoniche separate dai segmenti JSON), `cache`, `cache_meta` (provenienza della cache senza invalidare voci preesistenti) e `source_state` (pausa globale persistente della fonte anche dopo riavvio). Migrazione atomica da database legacy (`jobs`, `user_version = 0`) e dalle versioni 1 e 2, preservando ID, parametri, cache, offerte e indici completati anche fuori ordine.
- **Errori temporanei di Google Flights**. In caso di `callback_error` l’app riprova una volta. Se l’errore persiste, accantona la tratta e prosegue con le altre. Dopo tre verifiche consecutive fallite la ricerca attende 15 secondi e riparte da sola. Se gli errori continuano, le attese successive durano 45 e 120 secondi. Una risposta valida dalla rete azzera il conteggio. Durante l’attesa puoi fermare la ricerca e le altre ricerche proseguono.
- **Recupero delle tratte mancanti**. Al termine della prima scansione l’app riprova automaticamente solo le tratte con `callback_error`, per un massimo di tre passaggi a distanza di 15, 45 e 120 secondi. Se il servizio resta indisponibile o i tentativi si esauriscono, l’app conserva i risultati parziali e permette di riprendere le verifiche mancanti. Una risposta in errore non viene salvata in cache né trattata come assenza di voli.
- **Classificazione esiti, circuit breaker strutturale e pausa globale**: `flight_source.py` classifica gli esiti in offerte verificabili, vuoto confermato (previa verifica di coerenza rotta/date laddove disponibile), voli riconosciuti senza prezzo, risposta parzialmente leggibile, schema ignoto, pagina incompleta, callback in errore e restrizione, con diagnostica strutturata priva di HTML, cookie o token. Una singola chiave illeggibile o parzialmente leggibile viene differita (conservando le offerte verificabili estratte) mentre la ricerca prosegue; due chiavi distinte con lo stesso errore strutturale sospendono nuove richieste. HTTP 403/429, verifica traffico, consenso e HTTP 503 applicano `Retry-After` (numerico e data HTTP), fermano globalmente nuovi avvii incluse nuove ricerche (lasciando fruibile la cache fresca e salvando le richieste già avviate) e persistono causa e scadenza in SQLite. I limiti di pianificazione e ritmo sono limiti interni dell'app, distinti da eventuali `Retry-After` comunicati dalla fonte; nessuna garanzia è offerta sulla disponibilità di Google Flights.
- **Raggruppamento nativo multi-aeroporto e sweep A/R senza falsi negativi**: per le tratte singole e per le ricerche A/R flessibili (`alternate`/`openjaw`), il worker partiziona gli scali pendenti della stessa data in rettangoli disgiunti fino a `7 × 7` aeroporti per chiamata HTTP, ripiegando automaticamente sulla verifica per singola coppia se un batch incontra un `callback_error` o una risposta parziale. Con A/R a scalo fisso (`alternate=false, openjaw=false`), le rotte con tratte singole attive vengono interrogate direttamente `1 × 1` in ordine crescente di prezzo, mentre le rotte prive di voli singoli vengono verificate tramite uno sweep multi-aeroporto che scarta in blocco le rotte realmente vuote e riverifica singolarmente eventuali tariffe solo-A/R.
- **Riduzione chiamate split senza perdita di copertura**: per i soli biglietti separati, un ritorno viene marcato `superfluous` (senza scrivere un vuoto artificiale in cache) soltanto quando tutte le andate compatibili per aeroporti, date, durate e flessibilità hanno restituito vuoto confermato con provenienza valida e la stessa chiave non serve come andata. Le quotazioni A/R non vengono mai escluse dal prezzo o dall'esito delle singole; una vecchia voce `[]` in cache senza provenienza resta riutilizzabile ma non abilita l'esclusione di ritorni.
- **Worker a coda indicizzata**: risvegliato su evento da creazione, ripresa e completamento, con turnazione round-robin tra ricerche attive. Con ricerche concluse il worker inattivo non legge documenti storici; `GET /api/searches` legge solo i metadati.
- **Prezzi e paginazione**. `fare_index.py` ordina gruppi di ritorni compatibili e carica solo i dettagli della pagina richiesta. Le schede aperte sulla stessa ricerca condividono il calcolo finché cambia solo l’avanzamento. I filtri per voli diretti e budget agiscono sulle offerte raccolte.
- **Aggiornamenti in tempo reale**. La ricerca parte mentre viene calcolata la stima. Il browser riutilizza lo stesso `Idempotency-Key` se perde la risposta alla creazione. Durante la ricerca il server può attendere fino a sei secondi per inviare un aggiornamento, senza tenere aperta una transazione. La mappa si carica quando entra in vista e la cartografia viene elaborata in un Web Worker.

## Verifiche e benchmark locali
Tutte le prove usano database temporanei in `.runtime/` e fonte simulata, senza accedere a Google Flights e senza toccare la persistenza reale (`searches.sqlite3`).

Comandi di verifica:
```powershell
.\.venv\Scripts\python.exe -m unittest -v test_engine test_performance test_source test_ranking test_resilience
node --check static/app.js
node --check static/map.js
node --check static/geography.js
node tests/ui.test.cjs
.\.venv\Scripts\python.exe scripts/benchmark.py
```

La suite comprende 131 test Python e 28 test JavaScript. Per verificare anche i flussi desktop e mobili con Chrome installato, rendi disponibile `playwright-core` a Node e avvia `python scripts/check_browser.py` nell’ambiente virtuale.

Nella prova locale con 1.480 offerte e 60.000 combinazioni, la prima pagina ha richiesto circa 56 ms nel processo e 64 ms via HTTP locale. Il picco di memoria misurato da `tracemalloc` è stato di 1,86 MiB. Il benchmark della coda usa una latenza simulata di 250 ms e un intervallo di 40 ms tra gli avvii. Le ricerche reali dipendono dai tempi di Google Flights, dal ritmo adattivo e dalle eventuali pause imposte dalla fonte.

## Risposte senza offerte e compatibilità Google Flights
Il parser (`flight_source.py`) decodifica direttamente i record dal payload `script.ds:1` di Google Flights: legge entrambi i gruppi (voli consigliati e altri voli), elimina i duplicati, ignora le singole righe senza prezzo (`Price unavailable`) senza bloccare le offerte valide della stessa risposta e gestisce l'assenza di campi opzionali (metadati compagnie/alleanze, emissioni CO2, tipo aeromobile). Riconosce inoltre le risposte valide senza offerte sia con suggerimenti per aeroporti vicini sia nelle varianti prive di suggerimenti (inclusi widget/flag opzionali come collegamenti ferroviari), completando la singola richiesta con zero offerte. Consenso, HTTP 403/429, errori espliciti di Google (`errorHasStatus: true`) e formati sconosciuti continuano a sospendere la ricerca con log diagnostico lato server.
