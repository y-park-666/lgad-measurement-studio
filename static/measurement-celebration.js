(() => {
  'use strict';

  const preferenceKey = 'lgad-completion-fireworks';
  const finishedStatuses = new Set(['completed', 'stopped', 'failed', 'interrupted']);

  function create({toggle, workspace}) {
    const finishedRuns = new Set();
    let initialized = false;
    let cancelPlayback;

    try {
      toggle.checked = localStorage.getItem(preferenceKey) === 'true';
    } catch { /* The toggle still works for this page without storage. */ }

    toggle.addEventListener('change', () => {
      if (!toggle.checked) cancelPlayback?.();
      try {
        localStorage.setItem(preferenceKey, String(toggle.checked));
      } catch { /* Storage may be unavailable. */ }
    });
    window.addEventListener('storage', event => {
      if (event.key !== preferenceKey) return;
      toggle.checked = event.newValue === 'true';
      if (!toggle.checked) cancelPlayback?.();
    });

    async function celebrate() {
      cancelPlayback?.();
      const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      const duration = still ? 1800 : 4600;
      const overlay = document.createElement('div');
      overlay.className = 'completion-fireworks';
      overlay.setAttribute('aria-hidden', 'true');
      overlay.style.setProperty('--celebration-duration', `${duration}ms`);
      const art = document.createElement('pre');
      overlay.append(art);
      document.body.append(overlay);

      let frameRequest;
      const startedAt = performance.now();
      const timer = window.setTimeout(clear, duration);
      cancelPlayback = clear;

      function clear() {
        window.clearTimeout(timer);
        if (frameRequest !== undefined) window.cancelAnimationFrame(frameRequest);
        overlay.remove();
        cancelPlayback = undefined;
      }

      try {
        const {default: fireworks, meta} = await import('/vendor/ascii-rest-fireworks.js');
        if (cancelPlayback !== clear) return;
        const render = fireworks();
        art.textContent = render(0);
        if (still) return;

        let lastFrame = 0;
        function draw(now) {
          const elapsed = now - startedAt;
          if (elapsed >= duration) {
            clear();
            return;
          }
          const frame = Math.floor(elapsed * meta.fps / 1000);
          if (frame !== lastFrame) {
            art.textContent = render(frame / meta.fps);
            lastFrame = frame;
          }
          frameRequest = window.requestAnimationFrame(draw);
        }
        frameRequest = window.requestAnimationFrame(draw);
      } catch { /* The gold highlight can finish even if ASCII loading fails. */ }
    }

    function update(state, view) {
      const firstSnapshot = !initialized;
      initialized = true;
      if (state.busy && state.operation === 'measurement') cancelPlayback?.();
      if (!state.run_id || state.busy || !finishedStatuses.has(state.status) || finishedRuns.has(state.run_id)) return;
      finishedRuns.add(state.run_id);
      if (firstSnapshot || !toggle.checked || state.status !== 'completed') return;
      if (state.measurement_system === workspace && state.mode === view.mode && state.kind === view.kind) celebrate();
    }

    return {update};
  }

  window.measurementCelebration = {create};
})();
