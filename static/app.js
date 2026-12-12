document.addEventListener("DOMContentLoaded", function () {
  const propertySelect = document.querySelector("#hot-tub-property");
  if (propertySelect) {
    const updateCustomerContext = function () {
      const selectedOption = propertySelect.options[propertySelect.selectedIndex];
      if (!selectedOption) {
        return;
      }
      const fields = {
        name: selectedOption.dataset.customerName || "Not set",
        phone: selectedOption.dataset.customerPhone || "Not set",
        email: selectedOption.dataset.customerEmail || "Not set",
        preferred: selectedOption.dataset.customerPreferred || "Not set",
        "lead-status": selectedOption.dataset.customerLeadStatus || "Not set",
        billing: selectedOption.dataset.customerBilling || "Not set"
      };
      Object.keys(fields).forEach(function (fieldName) {
        const field = document.querySelector(
          "[data-customer-field='" + fieldName + "']"
        );
        if (field) {
          field.textContent = fields[fieldName];
        }
      });
    };
    propertySelect.addEventListener("change", updateCustomerContext);
  }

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
