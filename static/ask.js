// Swap in fresh progress every few seconds until the request is finished.
(() => {
  const progress = document.querySelector("[data-ask-progress]");

  const refresh = async () => {
    try {
      const response = await fetch(location.href);
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const latest = page.querySelector("[data-ask-progress]");
      // Missing when the login has expired: reload, so the login page shows.
      if (!latest) return location.reload();
      if (latest.innerHTML !== progress.innerHTML) progress.innerHTML = latest.innerHTML;
      if (!latest.hasAttribute("data-unfinished")) return;
    } catch {
      // A dropped connection; the next round tries again.
    }
    setTimeout(refresh, 4000);
  };

  if (progress.hasAttribute("data-unfinished")) setTimeout(refresh, 2000);
})();
