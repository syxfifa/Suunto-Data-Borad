(() => {
  const input = document.getElementById("workout-tags-input");
  if (!input) return;
  document.querySelectorAll(".quick-tag-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tag = btn.dataset.tag || "";
      const list = input.value.split(/[,，、;；]/).map((s) => s.trim()).filter(Boolean);
      const idx = list.findIndex((s) => s.toLowerCase() === tag.toLowerCase());
      if (idx >= 0) list.splice(idx, 1);
      else list.push(tag);
      input.value = list.join(", ");
    });
  });
})();
