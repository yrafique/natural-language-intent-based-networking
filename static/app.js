// Everything works without this file. It adds copy, a busy state and the growing text box.
const box = document.querySelector("textarea");
if (box) {
  const echo = box.previousElementSibling;
  // The marks describe the last result, so they go as soon as the text changes.
  box.addEventListener("input", () => { echo.textContent = (box.value || box.placeholder) + "\u200b"; });
  box.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); box.form.requestSubmit(); }
  });
  const button = box.form.querySelector("[type=submit]");
  const label = button.textContent;
  box.form.addEventListener("submit", () => { button.textContent = "Reading…"; button.disabled = true; });
  addEventListener("pageshow", () => { button.textContent = label; button.disabled = false; });
}
for (const button of document.querySelectorAll("[data-copy]")) {
  button.hidden = !navigator.clipboard;
  button.setAttribute("aria-live", "polite");
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent.trim());
      button.textContent = "Copied";
    } catch { button.textContent = "Copy failed"; }
    setTimeout(() => { button.textContent = "Copy"; }, 1600);
  });
}
