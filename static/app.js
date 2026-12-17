
document.addEventListener("DOMContentLoaded", () => {
  /**
   * Update customer context when the selected property changes.
   */
  const propertySelect = document.querySelector("#hot-tub-property");

  if (propertySelect) {
    const updateCustomerContext = () => {
      const selectedOption = propertySelect.selectedOptions[0];

      if (!selectedOption) return;

      const customerFields = {
        name: selectedOption.dataset.customerName || "Not set",
        phone: selectedOption.dataset.customerPhone || "Not set",
        email: selectedOption.dataset.customerEmail || "Not set",
        preferred: selectedOption.dataset.customerPreferred || "Not set",
        "lead-status": selectedOption.dataset.customerLeadStatus || "Not set",
        billing: selectedOption.dataset.customerBilling || "Not set",
      };

      Object.entries(customerFields).forEach(([fieldName, value]) => {
        const field = document.querySelector(
          `[data-customer-field="${fieldName}"]`
        );

        if (field) {
          field.textContent = value;
        }
      });

      const contextStatus = document.querySelector(
        "[data-customer-context-status]"
      );

      if (contextStatus) {
        contextStatus.textContent =
          `Customer context updated to ${customerFields.name}.`;
      }
    };

    propertySelect.addEventListener("change", updateCustomerContext);
  }

  /**
   * Handle accessible form validation.
   */
  document.querySelectorAll("form").forEach((form) => {
    form.addEventListener(
      "invalid",
      (event) => {
        const control = event.target;

        if (!control || typeof control.setAttribute !== "function") {
          return;
        }

        control.setAttribute("aria-invalid", "true");

        if (!control.getAttribute("aria-describedby")) {
          control.setAttribute(
            "aria-describedby",
            "validation-instructions"
          );
        }
      },
      true
    );

    form.addEventListener("input", (event) => {
      const control = event.target;

      if (control && typeof control.removeAttribute === "function") {
        control.removeAttribute("aria-invalid");
      }
    });
  });

  /**
   * Toggle additional note fields based on checkbox state.
   */
  document.querySelectorAll("[data-toggle-note]").forEach((checkbox) => {
    const noteName = checkbox.getAttribute("data-toggle-note");
    const noteField = document.querySelector(
      `[data-note="${noteName}"]`
    );

    if (!noteField) return;

    checkbox.addEventListener("change", () => {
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
