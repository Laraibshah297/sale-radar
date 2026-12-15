// Tick & strike: rates roll into their slot and fake "was" prices get struck when a board row
// scrolls into view. CSS does the motion (see app.css, "tick + strike"); this only marks rows.
(function () {
  var rows = document.querySelectorAll('.board[data-tick] > li');
  if (!rows.length) return;
  var show = function (el) { el.classList.add('on'); };
  if (!('IntersectionObserver' in window)) { rows.forEach(show); return; }
  var io = new IntersectionObserver(function (entries) {
    entries.forEach(function (e) { if (e.isIntersecting) { show(e.target); io.unobserve(e.target); } });
  }, { rootMargin: '0px 0px -8% 0px' });
  rows.forEach(function (r) { io.observe(r); });
})();
