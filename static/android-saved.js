/* Loaded after app.js in the Android package only. */
(() => {
  if (!document.body.classList.contains('android-app')) return;
  const storageKey = 'flight-finder.saved.v1';
  const main = document.querySelector('main');
  const bookmark = '<svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><path d="M5 4a1 1 0 0 1 1-1h12a1 1 0 0 1 1 1v17l-7-5-7 5z"/></svg>';
  const magnifier = '<svg class="icon" aria-hidden="true" viewBox="0 0 24 24"><circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>';
  const tabs = [
    ['ricerca', 'Cerca', magnifier], ['mappa', 'Mappa', icon('target')],
    ['offerte', 'Risultati', icon('plane')], ['saved', 'Salvati', bookmark],
  ];
  main.insertAdjacentHTML('afterend', `
    <main id="saved" class="shell" hidden aria-labelledby="savedTitle">
      <h1 id="savedTitle" tabindex="-1">Salvati</h1>
      <p>Su questo dispositivo. Riconferma i prezzi su Google Flights.</p>
      <section><h2>Ricerche</h2><div id="savedSearches"></div></section>
      <section><h2>Voli</h2><div id="savedOffers"></div></section>
    </main>
    <div role="status" id="saveNotice"></div>
    <nav id="appNav" aria-label="Navigazione principale">
      ${tabs.map(([id, label, glyph]) => `<button type="button" aria-controls="${id}">${glyph}${label}</button>`).join('')}
    </nav>`);
  $('search').insertAdjacentHTML('afterend', `<button type="button" class="secondary" id="saveTrip">${bookmark} Salva ricerca</button>`);
  let timer;
  function notify(message) {
    clearTimeout(timer);
    $('saveNotice').textContent = message;
    timer = setTimeout(() => { $('saveNotice').textContent = ''; }, 3000);
  }

  let library = { searches: [], offers: [] };
  try {
    const stored = JSON.parse(localStorage.getItem(storageKey));
    if (stored) {
      stored.searches.forEach(routeSummary);
      stored.offers.forEach(offer => card(offer));
      library = stored;
    }
  } catch {
    notify('Impossibile leggere i salvataggi.');
  }

  function commit(changes, message) {
    const next = { ...library, ...changes };
    try {
      localStorage.setItem(storageKey, JSON.stringify(next));
    } catch {
      notify('Salvataggio non riuscito. Controlla lo spazio disponibile.');
      return false;
    }
    library = next;
    notify(message);
    return true;
  }

  $('saveTrip').onclick = () => {
    clearFieldError();
    const trip = params();
    if (!validateTrip(trip)) return;
    if (library.searches.some(item => JSON.stringify(item) === JSON.stringify(trip))) {
      notify('Ricerca già salvata.');
      return;
    }
    commit({ searches: [trip, ...library.searches] }, 'Ricerca salvata.');
  };

  function updateBookmarks() {
    const keys = new Set(library.offers.map(offerKey));
    for (const button of $('results').querySelectorAll('.save-offer')) {
      const saved = keys.has(button.closest('.offer').dataset.offerKey);
      button.setAttribute('aria-pressed', saved);
      button.lastChild.textContent = saved ? 'Volo salvato' : 'Salva volo';
    }
  }

  window.attachOfferBookmark = (node, offer) => {
    const key = offerKey(offer);
    const saved = library.offers.some(item => offerKey(item) === key);
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'save-offer';
    button.setAttribute('aria-label', 'Salva volo');
    button.setAttribute('aria-pressed', saved);
    button.innerHTML = bookmark + (saved ? 'Volo salvato' : 'Salva volo');
    button.onclick = () => {
      const remove = button.getAttribute('aria-pressed') === 'true';
      const offers = remove ? library.offers.filter(item => offerKey(item) !== key) : [offer, ...library.offers];
      if (commit({ offers }, remove ? 'Volo rimosso.' : 'Volo salvato.')) updateBookmarks();
    };
    node.querySelector('.offer-buy').append(button);
  };

  function renderSaved() {
    const searches = $('savedSearches');
    const offers = $('savedOffers');
    searches.innerHTML = library.searches.map(trip => {
      const details = [dateRange(trip.start, trip.end), trip.roundtrip ? `${trip.min}–${trip.max} notti` : 'Solo andata'];
      if (trip.max_price) details.push('Fino a ' + money(trip.max_price));
      if (trip.alternate) details.push('Rientro alternativo');
      if (trip.openjaw) details.push('Ritorno da un altro aeroporto');
      if (trip.split_only) details.push('Solo biglietti separati');
      if (!trip.refresh_prices) details.push('Riusa prezzi');
      return `<article class="saved-trip"><h3>${esc(routeSummary(trip))}</h3>
        <p>${esc(details.join(' · '))}</p>
        <button type="button" class="secondary">${icon('edit')} Usa ricerca</button></article>`;
    }).join('') || '<p>Usa “Salva ricerca” nel modulo di viaggio per ritrovare qui le tue impostazioni.</p>';
    offers.innerHTML = library.offers.map(offer => card(offer)).join('') ||
      '<p>Scegli “Salva volo” nei risultati per conservare itinerario, prezzo e link.</p>';
    for (const [list, key] of [[searches, 'searches'], [offers, 'offers']]) {
      list.querySelectorAll('article').forEach((article, index) => {
        if (list === searches) {
          article.querySelector('button').onclick = () => {
            const trip = library.searches[index];
            loadCriteria(trip);
            $('useCache').checked = !trip.refresh_prices;
            navigate('ricerca');
            if (trip.start < iso(new Date())) notify('Aggiorna le date prima di cercare.');
          };
        }
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'remove-saved';
        remove.textContent = 'Rimuovi';
        remove.onclick = () => {
          const values = library[key].filter((_, i) => i !== index);
          if (!commit({ [key]: values }, list === offers ? 'Volo rimosso.' : 'Ricerca rimossa.')) return;
          updateBookmarks();
          renderSaved();
          const buttons = list.querySelectorAll('.remove-saved');
          (buttons[index] || buttons[index - 1] || $('savedTitle')).focus();
        };
        (article.querySelector('.offer-buy') || article).append(remove);
      });
    }
  }

  const nav = $('appNav');
  function highlight(id) {
    for (const button of nav.children) {
      if (button.getAttribute('aria-controls') === id) button.setAttribute('aria-current', 'location');
      else button.removeAttribute('aria-current');
    }
  }

  let previousScroll = 0;
  function navigate(id) {
    const saved = id === 'saved';
    if (saved && !main.hidden) previousScroll = window.scrollY;
    main.hidden = saved;
    $('saved').hidden = !saved;
    highlight(id);
    if (saved) {
      renderSaved();
      $('savedTitle').focus({ preventScroll: true });
      window.scrollTo({ top: 0, behavior: 'instant' });
    } else {
      const target = $(id);
      target.tabIndex = -1;
      target.focus({ preventScroll: true });
      target.scrollIntoView({ behavior: 'instant' });
    }
  }

  window.closeSaved = () => {
    if (!main.hidden) return false;
    main.hidden = false;
    $('saved').hidden = true;
    window.scrollTo({ top: previousScroll, behavior: 'instant' });
    trackSection();
    return true;
  };
  function trackSection() {
    if (main.hidden) return;
    const threshold = window.innerHeight * 0.35;
    const atBottom = window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 2;
    if (atBottom || $('offerte').getBoundingClientRect().top <= threshold) {
      highlight('offerte');
      return;
    }
    const mapTop = $('mappa').getBoundingClientRect().top;
    // On tablets both panels may share a row. Keep the selected panel active.
    const sameRow = Math.abs(mapTop - $('searchForm').getBoundingClientRect().top) < 2;
    const mapSelected = nav.querySelector('[aria-controls="mappa"]').hasAttribute('aria-current');
    highlight(mapTop <= threshold && (!sameRow || mapSelected) ? 'mappa' : 'ricerca');
  }
  for (const button of nav.children) button.onclick = () => navigate(button.getAttribute('aria-controls'));
  document.querySelector('.brand').onclick = event => {
    event.preventDefault();
    window.closeSaved();
    window.scrollTo({ top: 0 });
  };
  $('history').addEventListener('click', () => window.closeSaved(), true);
  document.querySelector('.skip-link').addEventListener('click', () => window.closeSaved());
  window.addEventListener('scroll', trackSection, { passive: true });
  trackSection();
})();
