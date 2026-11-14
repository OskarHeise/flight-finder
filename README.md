# Flight Finder

Web app personale gratuita: aeroporti multipli o selezionati con cerchi sulla mappa, date esatte o intervalli, durata del soggiorno, confronto tra quotazioni A/R e biglietti singoli separati. Python 3.12; FastAPI; fast-flights 3.1.0; Leaflet 1.9.4; SQLite.

## Avvio
Da questa cartella: `powershell -ExecutionPolicy Bypass -File .\start.ps1`. Aprire http://localhost:8010. Sul telefono usare http://IP-DEL-PC:8010 nella stessa rete, con PC acceso. Il server ascolta sulla rete domestica e non prevede autenticazione. Non esporlo direttamente a Internet.

## Come cercare
Inserire codici IATA separati da virgole oppure cercare un aeroporto per città/nome. La selezione sulla mappa usa il gruppo Partenza o Destinazione: clic per creare un cerchio, trascinamento del centro e cursore per il raggio; i due gruppi mantengono cerchi distinti. I codici restano modificabili per escludere aeroporti. Il catalogo locale OurAirports contiene aeroporti con servizio di linea dichiarato.

Date uguali = partenza fissa. Un intervallo cerca ogni data inclusa; per A/R ogni durata tra minimo e massimo viene inclusa. Default 7 giorni, con scorciatoie per 7/30/90 giorni, 3–7 notti, adulto singolo economy EUR. Il ritorno può cadere dopo l'ultimo giorno dell'intervallo di partenza. Il calcolo mostra il numero di richieste; le ricerche ampie possono richiedere ore. Limiti espliciti: 366 date di partenza e 90 notti di soggiorno. Le ricerche con una stima preliminare superiore a 30.000 richieste vengono rifiutate esplicitamente prima di allocare il piano; nessun risultato viene tagliato silenziosamente.

Offerte progressive ordinate per prezzo e paginate, cache 30 minuti, cronologia SQLite, arresto e ripresa. Fino a 3 richieste in parallelo, con almeno 1 secondo tra gli avvii globali. Le richieste identiche in corso condividono la cache; i blocchi della fonte sospendono il lavoro senza tentativi automatici. Annullamento prima delle nuove richieste; le richieste già in corso possono ancora terminare e i loro risultati vengono conservati; alla ripresa non viene ripetuto il lavoro completato. Riavviare il server marca come interrotte le ricerche attive. Blocchi e risposte non leggibili sospendono la ricerca anziché essere interpretati come assenza di voli.

## Prezzi e copertura
Fonte non ufficiale Google Flights tramite fast-flights, senza abbonamenti e senza chiavi API. Nessun servizio a pagamento e nessun prezzo simulato. La fonte può limitare le richieste o cambiare formato. Non si garantiscono prezzi minimi assoluti né tutti i voli del mercato. Le pagine della fonte possono presentare arrotondamenti.

- Sola andata: prezzo e tratte ricevuti dalla fonte.
- Due biglietti separati: somma di due offerte indipendenti compatibili con date/durata e aeroporti scelti. Due acquisti necessari; prezzi e disponibilità da ricontrollare. Trasferimenti tra aeroporti non inclusi.
- A/R da: quotazione totale restituita da Google per l'andata proposta e le date A/R richieste. Il ritorno non è ancora selezionato; dettagli e prezzo finale vanno confermati sul sito. Non viene inventato un orario di ritorno e non viene raddoppiato il prezzo dell'andata.

Bagagli, extra e condizioni non specificati sono da verificare. Niente pagamenti o prenotazioni nell'app. Non vengono costruite coincidenze autonome su biglietti separati. I link aprono la ricerca Google corrispondente: occorre selezionare e riconfermare l'offerta.

Mappa: tile OpenStreetMap online con attribuzione; evitare uso massivo. Libreria Leaflet servita localmente; dataset OurAirports salvato localmente al primo download.

## Installazione e verifiche
Ambiente già installato in `.venv`. Su un altro PC: `py -3.12 -m venv .venv`, poi `.venv\Scripts\python.exe -m pip install -r requirements.txt`.
Test: `.venv\Scripts\python.exe -m unittest -v test_engine test_performance test_source`; `node --check static/app.js`; `node tests/ui.test.cjs`. Benchmark locale: `.venv\Scripts\python.exe scripts/benchmark.py`.
La versione iniziale era stata verificata con una ricerca reale VCE–BCN 14–18 dicembre 2026. Per questo aggiornamento: 32 test Python su motore, cache, concorrenza, pausa/ripresa e risultati; 4 test JavaScript dei controlli e del rendering. Una richiesta live VCE–BCN del 15 dicembre 2026 ha restituito 7 offerte in 0,89 secondi senza cache (misura singola, non confronto prima/dopo). La verifica visiva nel browser non è stata completata: browser integrato non disponibile e avvio Playwright bloccato da Windows (accesso negato alle pipe).

## Miglioramenti delle prestazioni
- Ricerca concorrente con limite globale agli avvii e deduplicazione delle richieste simultanee; stato persistente per gli indici completati, anche fuori ordine.
- Ritorni indicizzati per rotta e data: il confronto considera solo le notti compatibili, evitando scansioni inutili.
- Cache delle combinazioni ordinate: aggiornare pagina o filtro non ricalcola ogni volta gli stessi risultati. SQLite in WAL e connessioni chiuse dopo ogni operazione.
- Stima che distingue richieste da cache e richieste di rete; migliore prezzo, percentuale, numero di offerte e tempo residuo indicativo. Il tempo residuo può aumentare con latenze, pause o blocchi.
- Aggiornamenti ogni 1,5 secondi soltanto per ricerche attive e scheda visibile; schede risultato riscritte solo quando cambiano i dati. Default ridotto a 7 giorni per ottenere i primi risultati prima.

Benchmark riproducibile del 14 novembre 2026: 12 richieste simulate, latenza 100 ms e intervalli ridotti in proporzione 3:1: **2,200 s → 0,466 s (4,7×)**. Con 370 offerte di test, 10 letture ripetute dei risultati: **2,207 s ricalcolati → 0,000110 s dalla cache in memoria**, escluso accesso HTTP/SQLite. Sono misure locali sintetiche, non una promessa sui tempi di Google Flights; la velocità effettiva dipende dalla fonte e dai suoi limiti.


## Risposte senza offerte e compatibilità Google Flights
Il parser distingue le risposte di ricerca vuote riconosciute dalle risposte sconosciute o bloccate. Una rotta senza voli con suggerimenti Google per aeroporti vicini viene completata con zero offerte e non sospende le altre rotte. Consenso, HTTP 403/429 e formati sconosciuti restano errori espliciti: non diventano assenza di voli.

L'adattatore `flight_source.py` legge entrambi i gruppi Google (voli consigliati e altri voli), elimina i duplicati e delega la decodifica delle tratte alla versione installata di fast-flights. La cache delle query usa una nuova versione per evitare il riuso delle vecchie risposte che omettevano il primo gruppo. Gli indici già completati nelle ricerche esistenti restano conservati. La cronologia si aggiorna anche quando la ricerca cambia stato.

I test `test_source.py` coprono risposte senza offerte, gruppi singoli e doppi, duplicati, consenso, dati incompleti, cache e limiti della fonte. I fixture minimi derivano dalle strutture osservate nelle risposte TSF–BCN e VCE–BCN del 14 novembre 2026; non contengono sessioni Google o pagine complete.
