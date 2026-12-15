// Small progressive enhancements. Every form still works without JavaScript.

// Submit a form as soon as a marked control changes (sale bar, photo picker).
document.addEventListener("change", (e) => {
  const el = e.target.closest("[data-autosubmit]");
  if (el && el.form) el.form.requestSubmit();
});

// Confirm destructive actions.
document.addEventListener("submit", (e) => {
  const msg = e.target.dataset.confirm;
  if (msg && !window.confirm(msg)) e.preventDefault();
});

// Click-to-sort tables: <table class="sortable"> with <th data-sort="num|text"> and <td data-v="...">.
document.querySelectorAll("table.sortable").forEach((table) => {
  const heads = table.querySelectorAll("th[data-sort]");
  heads.forEach((th) => {
    th.tabIndex = 0;
    th.setAttribute("role", "button");
    const sort = () => {
      const idx = th.cellIndex;
      const numeric = th.dataset.sort === "num";
      const dir = th.getAttribute("aria-sort") === "ascending" ? -1 : 1;
      heads.forEach((h) => h.removeAttribute("aria-sort"));
      th.setAttribute("aria-sort", dir === 1 ? "ascending" : "descending");
      const body = table.tBodies[0];
      const rows = Array.from(body.rows).filter((r) => r.cells.length > idx);
      const val = (r) => {
        const c = r.cells[idx];
        const v = c.dataset.v !== undefined ? c.dataset.v : c.textContent.trim();
        return numeric ? (v === "" ? null : parseFloat(v)) : v.toLowerCase();
      };
      rows.sort((a, b) => {
        const x = val(a), y = val(b);
        if (x === null && y === null) return 0;
        if (x === null) return 1;        // blanks always last
        if (y === null) return -1;
        return (x < y ? -1 : x > y ? 1 : 0) * dir;
      });
      rows.forEach((r) => body.appendChild(r));
    };
    th.addEventListener("click", sort);
    th.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); sort(); } });
  });
});

// Packing slips on the Orders page: tick orders, then print them as one PDF.
(() => {
  const button = document.querySelector("[data-slip-print]");
  if (!button) return;
  const boxes = () => Array.from(document.querySelectorAll('input[form="slips"][name="id"]'));
  const all = document.querySelector("[data-check-all]");
  const count = document.querySelector("[data-slip-count]");
  const update = () => {
    const n = boxes().filter((b) => b.checked).length;
    count.textContent = n ? `${n} ticked order${n === 1 ? "" : "s"}` : "ticked orders";
    button.disabled = n === 0;
    if (all) all.checked = n > 0 && n === boxes().length;
  };
  document.addEventListener("change", (e) => {
    if (e.target.matches('input[form="slips"][name="id"]')) update();
  });
  all?.addEventListener("change", () => { boxes().forEach((b) => { b.checked = all.checked; }); update(); });
  document.querySelector("[data-select-unshipped]")?.addEventListener("click", () => {
    boxes().forEach((b) => { b.checked = b.hasAttribute("data-unshipped"); });
    update();
  });
  document.querySelector("[data-select-none]")?.addEventListener("click", () => {
    boxes().forEach((b) => { b.checked = false; });
    update();
  });
  update();
})();
