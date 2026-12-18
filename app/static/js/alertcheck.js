"use strict";

// Before an alert form (dashboard or pair page) is sent, POST /api/alerts/check asks whether
// the live price already meets the condition. If it does, the alert would fire on the next
// tick, so a confirmation appears under the form instead of sending it right away.
// The check only warns: when it fails or has no fresh price, the form is sent as usual and
// the server's own validation answers.

(() => {
  const CURRENCY_SIGNS = { EUR: "€" };
  const CONDITION_LABELS = { above: "iznad", below: "ispod" };

  function displaySymbol(form) {
    const field = form.elements.symbol;
    // The dashboard picks the pair in a <select>; the pair page has it in a hidden input.
    if (field instanceof HTMLSelectElement) return field.selectedOptions[0]?.textContent ?? "";
    return form.dataset.displaySymbol ?? field.value;
  }

  function formatAmount(value, symbol, display) {
    const quote = display.split("/")[1] ?? "";
    return `${formatPrice(value, false, symbol)} ${CURRENCY_SIGNS[quote] ?? quote}`.trim();
  }

  async function checkAlert(form) {
    const body = {
      symbol: form.elements.symbol.value,
      condition: form.elements.condition.value,
      target_price: form.elements.target_price.value.trim(),
    };
    try {
      const response = await fetch("/api/alerts/check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      // A 422 is left to the form's own request, which shows the error next to the form.
      if (!response.ok) return null;
      return { ...body, ...(await response.json()) };
    } catch (error) {
      console.warn("Could not check the alert before creating it", error);
      return null;
    }
  }

  function hideConfirm(form) {
    const next = form.nextElementSibling;
    if (next?.matches(".alert-confirm")) next.remove();
  }

  function showConfirm(form, check, create) {
    hideConfirm(form);
    const display = displaySymbol(form);
    const box = document.createElement("div");
    box.className = "alert-confirm";
    box.setAttribute("role", "alert");

    const text = document.createElement("p");
    text.textContent =
      `${display} je već ${CONDITION_LABELS[check.condition]} ` +
      `${formatAmount(check.target_price, check.symbol, display)} ` +
      `(trenutno ${formatAmount(check.current_price, check.symbol, display)}). ` +
      "Alert će se okinuti odmah. Da li ipak želiš da ga napraviš?";

    const createButton = document.createElement("button");
    createButton.type = "button";
    createButton.textContent = "Napravi";
    createButton.addEventListener("click", () => {
      hideConfirm(form);
      create();
    });

    const editButton = document.createElement("button");
    editButton.type = "button";
    editButton.textContent = "Izmeni cenu";
    editButton.addEventListener("click", () => {
      hideConfirm(form);
      form.elements.target_price.focus();
      form.elements.target_price.select();
    });

    const actions = document.createElement("div");
    actions.className = "alert-confirm-actions";
    actions.append(createButton, editButton);
    box.append(text, actions);
    form.after(box);
    createButton.focus();
  }

  document.addEventListener("htmx:confirm", (event) => {
    const form = event.detail.elt;
    if (!(form instanceof HTMLFormElement) || !form.matches(".alert-form")) return;
    event.preventDefault();
    checkAlert(form).then((check) => {
      // skipConfirmation=true, so sending does not run this check a second time.
      const create = () => event.detail.issueRequest(true);
      if (check?.already_met === true) showConfirm(form, check, create);
      else create();
    });
  });

  // A confirmation is about the values it was shown for; changing the form drops it.
  for (const form of document.querySelectorAll(".alert-form")) {
    for (const type of ["input", "change", "focusin"]) {
      form.addEventListener(type, () => hideConfirm(form));
    }
  }
})();
