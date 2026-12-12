document.addEventListener("DOMContentLoaded", function () {
  document.querySelectorAll("[data-toggle-note]").forEach(function (checkbox) {
    const noteName = checkbox.getAttribute("data-toggle-note");
    const noteField = document.querySelector("[data-note='" + noteName + "']");
    if (!noteField) {
      return;
    }
    checkbox.addEventListener("change", function () {
      noteField.hidden = !checkbox.checked;
      if (!checkbox.checked) {
        const input = noteField.querySelector("input");
        if (input) {
          input.value = "";
        }
      }
    });
  });
});
