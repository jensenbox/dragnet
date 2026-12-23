// Show a spinner while the browser waits for the next page of results.
(() => {
  const form = document.querySelector("[data-search-form]");
  const loading = document.querySelector("[data-search-loading]");
  const results = document.querySelector("[data-search-results]");

  const setLoading = (isLoading) => {
    loading.hidden = !isLoading;
    results.hidden = isLoading;
  };

  form.addEventListener("submit", () => setLoading(true));

  document.querySelector("[data-search-pages]")?.addEventListener("click", (event) => {
    // A modified click opens a tab or downloads, so this page is not waiting.
    const modified = event.ctrlKey || event.metaKey || event.shiftKey || event.altKey;
    if (event.target.closest("a") && !modified) {
      setLoading(true);
    }
  });

  // Esc cancels the page load. The browser's Stop button sends no event, so the
  // Search button stays enabled for another try.
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") setLoading(false);
  });

  // Back can restore this page as it was left, spinner included.
  window.addEventListener("pageshow", () => setLoading(false));
})();
