// Applies the saved theme before the page paints. Every page loads this first
// in <head>, without defer or async, so a light-theme user never sees a dark
// flash. It is a file rather than an inline script because the
// Content-Security-Policy (app/middleware.py) allows no inline scripts.
(function () {
  try {
    if (localStorage.getItem('daygle.theme') === 'dark') return;
  } catch (_err) { /* storage blocked: use the light default */ }
  document.documentElement.classList.add('light');
})();
