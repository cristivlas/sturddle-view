// Section accordion: flat disclosures (no card chrome, chevron left of the
// label) sharing one `name`, so opening one closes the others (native, no
// JS). Hosts put them in a fixed-height area so a switch never grows the
// dialog.

// Exactly one panel open at all times: the first starts open. Opening
// another closes the prior via the shared `name`. Collapsing the open panel
// (clicking its own header) instead advances to the next panel (wrap-
// around), so the set is never all-collapsed.
export function enforceOneOpen(items) {
  if (!items.length) return;
  items[0].open = true;
  // A panel opening in the same tick means the incoming hide is an accordion
  // swap (another panel took over) -- leave it. A hide with no such show is a
  // user self-collapse: roll to the next panel so the set is never all-closed.
  let swapping = false;
  for (const d of items) {
    d.addEventListener("wa-show", (ev) => {
      if (ev.target !== d) return;
      swapping = true;
      requestAnimationFrame(() => { swapping = false; });
    });
    d.addEventListener("wa-hide", (ev) => {
      if (ev.target !== d || swapping) return;
      const next = items[(items.indexOf(d) + 1) % items.length];
      requestAnimationFrame(() => { next.open = true; });
    });
  }
}

// A collapsed section disclosure in accordion `group`, header reading
// left-to-right: > Summary.
export function sectionDisclosure(group, summary, body, className = "") {
  const d = document.createElement("wa-details");
  d.summary = summary;
  d.iconPlacement = "start";
  d.name = group;
  d.className = `section-details ${className}`.trim();
  d.appendChild(body);
  return d;
}
