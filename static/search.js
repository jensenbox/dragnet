// Show a spinner while the browser waits for the next page of results.
(() => {
  const form = document.querySelector("[data-search-form]");
  const loading = document.querySelector("[data-search-loading]");
  const results = document.querySelector("[data-search-results]");
  const button = form.querySelector("button[type=submit]");

  const setLoading = (isLoading) => {
    loading.hidden = !isLoading;
    results.hidden = isLoading;
    button.disabled = isLoading;
  };

  form.addEventListener("submit", () => setLoading(true));

  document.querySelector("[data-search-pages]")?.addEventListener("click", (event) => {
    // A modified click opens a new tab, so this page is not waiting.
    if (event.target.closest("a") && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      setLoading(true);
    }
  });

  // Back can restore this page as it was left, spinner included.
  window.addEventListener("pageshow", () => setLoading(false));
})();
