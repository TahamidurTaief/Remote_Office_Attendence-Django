// Bar chart of expense claims by category (admin dashboard).
(function () {
  function read(id) {
    const element = document.getElementById(id);
    return element ? JSON.parse(element.textContent) || [] : [];
  }
  function draw() {
    const canvas = document.getElementById('expenseCategoryPieChart');
    if (!canvas) return;
    if (typeof Chart === 'undefined') { setTimeout(draw, 100); return; }
    const values = read('expense-values').map(Number);
    if (!values.some((value) => value > 0)) {
      const text = document.createElement('p');
      text.className = 'text-[13px] py-6 text-center';
      text.style.color = 'var(--text-muted)';
      text.textContent = 'No expense claims in this period.';
      canvas.parentElement.style.height = 'auto';
      canvas.replaceWith(text);
      return;
    }
    if (canvas.dataset.waiting === undefined) {  // drawn when somebody scrolls near it
      canvas.dataset.waiting = '';
      new IntersectionObserver((entries, observer) => {
        if (!entries.some((entry) => entry.isIntersecting)) return;
        observer.disconnect();
        if (canvas.isConnected) draw();
      }, { rootMargin: '120px' }).observe(canvas);
      return;
    }
    if (Chart.getChart(canvas)) Chart.getChart(canvas).destroy();
    const still = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    new Chart(canvas.getContext('2d'), {
      type: 'bar',
      data: {
        labels: read('expense-labels'),
        datasets: [{ data: values, backgroundColor: ['#8b5cf6', '#10b981', '#3b82f6', '#f59e0b', '#ec4899'], borderRadius: 4 }],
      },
      options: {
        indexAxis: 'y', responsive: true, maintainAspectRatio: false, animation: { duration: still ? 0 : 250 },
        plugins: { legend: { display: false } },
        scales: {
          x: { grid: { display: false }, ticks: { display: false } },
          y: { grid: { display: false }, ticks: { font: { size: 9 }, color: '#64748b' } },
        },
      },
    });
  }
  draw();
  // Loaded once, but the dashboard can be opened again.
  document.addEventListener('htmx:afterSettle', (event) => { if (event.target.id === 'ft-main-content') draw(); });
})();
