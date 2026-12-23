// Swap in fresh progress every few seconds until the request is finished.
(() => {
  const progress = document.querySelector("[data-ask-progress]");

  const refresh = async () => {
    try {
      // "manual", because an expired login redirects to another site, which fetch cannot read.
      const response = await fetch(location.href, { redirect: "manual" });
      if (response.type === "opaqueredirect") return location.reload();
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const latest = page.querySelector("[data-ask-progress]");
      // Absent from an error page, as during a deploy; the next round tries again.
      if (latest) {
        if (latest.innerHTML !== progress.innerHTML) progress.innerHTML = latest.innerHTML;
        if (!latest.hasAttribute("data-unfinished")) return;
      }
    } catch {
      // A dropped connection; the next round tries again.
    }
    setTimeout(refresh, 4000);
  };

  if (progress.hasAttribute("data-unfinished")) setTimeout(refresh, 2000);
})();
