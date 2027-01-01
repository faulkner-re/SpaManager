/**
 * Progressive enhancements for SpaManager pages.
 * Uses textContent only; never builds markup from strings.
 */
const CUSTOMER_FIELD_SOURCES = [
  ["name", "customerName"],
  ["phone", "customerPhone"],
  ["email", "customerEmail"],
  ["preferred", "customerPreferred"],
  ["lead-status", "customerLeadStatus"],
  ["billing", "customerBilling"],
];

/**
 * Show the selected property's customer in the hot-tub form card.
 */
function initCustomerContext() {
  const source = document.querySelector("[data-customer-source]");
  const card = document.querySelector("#hot-tub-customer-context");

  if (!source || !card) return;

  const fields = new Map();
  card.querySelectorAll("[data-customer-field]").forEach((element) => {
    fields.set(element.dataset.customerField, element);
  });
  const status = card.querySelector("[data-customer-context-status]");

  const update = () => {
    const option = source.selectedOptions[0];

    if (!option) return;

    CUSTOMER_FIELD_SOURCES.forEach(([fieldName, datasetKey]) => {
      const element = fields.get(fieldName);

      if (element) {
        element.textContent = option.dataset[datasetKey] || "Not set";
      }
    });

    if (status) {
      status.textContent =
        `Customer context updated to ${option.dataset.customerName || "Not set"}.`;
    }
  };

  source.addEventListener("change", update);
}

/**
 * Flag invalid controls and clear the flag once they are valid again.
 * Listeners sit on the document, so every form is covered by one pair.
 */
function initValidation() {
  document.addEventListener(
    "invalid",
    (event) => {
      const control = event.target;

      if (!control.form) return;

      control.setAttribute("aria-invalid", "true");

      if (!control.hasAttribute("aria-describedby")) {
        control.setAttribute("aria-describedby", "validation-instructions");
      }
    },
    true
  );

  document.addEventListener("input", (event) => {
    const control = event.target;

    if (!control.form) return;

    if (control.validity.valid) {
      control.removeAttribute("aria-invalid");
    }
  });
}

/**
 * Show a short-note field only while its checkbox is checked.
 */
function initNoteToggles() {
  document.querySelectorAll("[data-toggle-note]").forEach((checkbox) => {
    const wrapper = checkbox.closest(".checkbox-field");
    const noteField = wrapper ? wrapper.querySelector("[data-note]") : null;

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
}

/**
 * Show only the field groups that fit the selected equipment type.
 * Disabled groups are not submitted; the server also drops their values.
 */
function initEquipmentType() {
  const select = document.querySelector("[data-equipment-type]");

  if (!select) return;

  const update = () => {
    document.querySelectorAll("[data-fits-types]").forEach((group) => {
      const fits = group.dataset.fitsTypes.split("|").includes(select.value);
      group.hidden = !fits;
      group.disabled = !fits;
    });
  };

  select.addEventListener("change", update);
  update();
}

document.addEventListener("DOMContentLoaded", () => {
  initCustomerContext();
  initValidation();
  initNoteToggles();
  initEquipmentType();
});
