// "ⓘ" buttons that explain trading terms. Templates only mark the spot with
// <span data-glossary="key"></span>; every text lives here, so wording changes stay in one file.
// The thresholds in the texts mirror app/config.py (stale_after_seconds,
// orderbook_stale_seconds, spread_warning_percent).
const GLOSSARY = {
  change24h: {
    question: "Šta je 24h promena?",
    text: "Za koliko se cena promenila u odnosu na cenu od pre 24 sata. Iskazana je u valuti para, npr. u evrima.",
  },
  change24hPercent: {
    question: "Šta je 24h %?",
    text: "Ista promena kao u koloni levo, ali u procentima. Zeleno znači rast, crveno pad.",
  },
  rolling: {
    question: "Šta su 1h % i 4h %?",
    text: "Promena cene u procentima za poslednji sat, odnosno poslednja četiri sata. Pokazuje kretanje cene u kraćem roku.",
  },
  highLow: {
    question: "Šta su 24h max i min?",
    text: "Najviša i najniža cena po kojoj se trgovalo u poslednja 24 sata.",
  },
  bid: {
    question: "Šta je kupovna cena?",
    text: "Najviša cena koju neki kupac trenutno nudi. Po toj ceni možeš odmah da prodaš.",
  },
  ask: {
    question: "Šta je prodajna cena?",
    text: "Najniža cena po kojoj neki prodavac trenutno nudi. Po toj ceni možeš odmah da kupiš.",
  },
  spread: {
    question: "Šta je spread?",
    text: "Razlika između prodajne i kupovne cene, u procentima. Mali spread znači da se parom lako trguje. Kada pređe 0,5 %, vrednost je istaknuta jer je tržište slabije.",
  },
  volume: {
    question: "Šta je volumen?",
    text: "Koliko je osnovne valute prometovano u tom periodu, npr. koliko BTC-a. Veći volumen znači da se aktivnije trguje.",
  },
  status: {
    question: "Šta znači status?",
    text: "Uživo: cena stiže redovno. Zastarelo: nova cena nije stigla duže od 15 sekundi. Nema podataka: cena još nije stigla.",
  },
  orderbook: {
    question: "Šta je knjiga naloga?",
    text: "Spisak ponuda za kupovinu (zeleno) i prodaju (crveno) koje trenutno čekaju na berzi, poređanih po ceni.",
  },
  orderbookTotal: {
    question: "Šta je kolona Ukupno?",
    text: "Zbir količina od najbolje cene do tog reda. Pokazuje koliko bi se moglo kupiti ili prodati do te cene.",
  },
  imbalance: {
    question: "Šta je odnos kupaca i prodavaca?",
    text: "Koliki deo ponuđene količine u prikazanoj knjizi naloga čine kupci, a koliki prodavci. Ne predviđa kretanje cene.",
  },
  orderbookStale: {
    question: "Šta znači Zastarelo?",
    text: "Knjiga naloga nije osvežena duže od 5 sekundi, pa ponude možda više ne važe.",
  },
  candles: {
    question: "Šta su sveće?",
    text: "Svaka sveća prikazuje jedan interval: cenu na početku i na kraju, i najvišu i najnižu cenu u tom intervalu. Zelena znači rast, crvena pad.",
  },
};

(() => {
  // Long enough to move the mouse from the button onto the explanation without it closing.
  const HIDE_DELAY_MS = 150;
  const GAP_PX = 6;
  const EDGE_PX = 8;

  // One explanation per term, shared by every button for that term. They live in <body> with
  // fixed positioning, so a scrolling table cannot clip them.
  const tips = new Map();
  let active = null; // { button, tip, pinned }
  let hideTimer = null;

  function tipFor(key) {
    if (tips.has(key)) return tips.get(key);
    const tip = document.createElement("div");
    tip.id = `glossary-${key}`;
    tip.className = "glossary-tip";
    tip.setAttribute("role", "tooltip");
    tip.hidden = true;
    tip.textContent = GLOSSARY[key].text;
    tip.addEventListener("pointerenter", cancelHide);
    tip.addEventListener("pointerleave", scheduleHide);
    document.body.append(tip);
    tips.set(key, tip);
    return tip;
  }

  function position(button, tip) {
    const anchor = button.getBoundingClientRect();
    const box = tip.getBoundingClientRect();
    const maxLeft = window.innerWidth - box.width - EDGE_PX;
    const left = Math.max(EDGE_PX, Math.min(anchor.left + anchor.width / 2 - box.width / 2, maxLeft));
    // Below the button, or above it when there is no room left underneath.
    const below = anchor.bottom + GAP_PX;
    const top = below + box.height > window.innerHeight - EDGE_PX
      ? Math.max(EDGE_PX, anchor.top - GAP_PX - box.height)
      : below;
    tip.style.left = `${left}px`;
    tip.style.top = `${top}px`;
  }

  function show(button, pinned) {
    cancelHide();
    const tip = document.getElementById(button.getAttribute("aria-describedby"));
    if (active !== null && active.button !== button) hide();
    active = { button, tip, pinned: pinned || active?.pinned === true };
    button.setAttribute("aria-expanded", "true");
    tip.hidden = false;
    position(button, tip);
  }

  function hide() {
    cancelHide();
    if (active === null) return;
    active.tip.hidden = true;
    active.button.setAttribute("aria-expanded", "false");
    active = null;
  }

  function cancelHide() {
    clearTimeout(hideTimer);
    hideTimer = null;
  }

  function scheduleHide() {
    // Hover only opens it; a click or the keyboard focus keeps it open.
    if (active === null || active.pinned || document.activeElement === active.button) return;
    cancelHide();
    hideTimer = setTimeout(hide, HIDE_DELAY_MS);
  }

  function createButton(slot) {
    const key = slot.dataset.glossary;
    const entry = GLOSSARY[key];
    if (entry === undefined) {
      console.error(`Unknown glossary term "${key}"`);
      return;
    }
    const button = document.createElement("button");
    button.type = "button";
    button.className = "glossary-button";
    button.textContent = "ⓘ";
    button.setAttribute("aria-label", entry.question);
    button.setAttribute("aria-describedby", tipFor(key).id);
    button.setAttribute("aria-expanded", "false");

    // Touch and pen get no hover: a tap opens it through the click below.
    button.addEventListener("pointerenter", (event) => {
      if (event.pointerType === "mouse") show(button, false);
    });
    button.addEventListener("pointerleave", (event) => {
      if (event.pointerType === "mouse") scheduleHide();
    });
    button.addEventListener("focus", () => show(button, false));
    button.addEventListener("blur", () => {
      if (active?.button === button) hide();
    });
    button.addEventListener("click", () => {
      if (active?.button === button && active.pinned) {
        hide();
      } else {
        show(button, true);
      }
    });
    slot.replaceWith(button);
  }

  document.querySelectorAll("[data-glossary]").forEach(createButton);

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && active !== null) hide();
  });
  document.addEventListener("pointerdown", (event) => {
    if (active === null) return;
    if (active.button.contains(event.target) || active.tip.contains(event.target)) return;
    hide();
  });
  // A fixed explanation would otherwise drift away from its button. Focusing a button can
  // scroll it into view, so closing on scroll would close what Tab just opened.
  function reposition() {
    if (active !== null) position(active.button, active.tip);
  }
  window.addEventListener("scroll", reposition, { capture: true, passive: true });
  window.addEventListener("resize", reposition);
})();
