(() => {
  const native = window.FlightFinderNative;
  if (!native) return;

  const originalFetch = window.fetch.bind(window);
  const pending = new Map();
  const session = crypto.randomUUID();
  let serial = 0;

  window.fetch = (input, options) => {
    if (typeof input !== 'string' || !input.startsWith('/api/') || input === '/api/airports') {
      return originalFetch(input, options);
    }

    return new Promise((resolve, reject) => {
      const signal = options?.signal;
      if (signal?.aborted) {
        reject(signal.reason);
        return;
      }

      const id = session + '-' + ++serial;
      const abort = () => {
        pending.delete(id);
        native.cancel(id);
        reject(signal.reason);
      };
      signal?.addEventListener('abort', abort, { once: true });
      pending.set(id, (code, body) => {
        signal?.removeEventListener('abort', abort);
        if (code) {
          resolve(new Response(body, { status: code, headers: { 'Content-Type': 'application/json' } }));
        } else {
          reject(new Error(body));
        }
      });

      try {
        native.request(id, input, options?.method || 'GET', options?.body || '',
          new Headers(options?.headers).get('Idempotency-Key') || '');
      } catch (error) {
        pending.delete(id);
        signal?.removeEventListener('abort', abort);
        reject(error);
      }
    });
  };

  window.FlightFinderAndroid = {
    receive(id, code, body) {
      const accept = pending.get(id);
      pending.delete(id);
      accept?.(code, body);
    },
    goBack() {
      const historyPanel = document.getElementById('historyPanel');
      if (historyPanel?.hidePopover && historyPanel.matches(':popover-open')) {
        historyPanel.hidePopover();
        return true;
      }
      return window.closeSaved?.() === true;
    },
  };

  document.addEventListener('click', event => {
    const link = event.target.closest?.('a[href]');
    if (!link || link.origin === location.origin || !['https:', 'http:'].includes(link.protocol)) return;
    event.preventDefault();
    native.openLink(link.href);
  });
})();
