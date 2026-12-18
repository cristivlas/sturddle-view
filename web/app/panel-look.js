// A panel's look: its Transparency (panel-fade.js) and Text color
// (panel-ink.js), each optional and unaware of the other. Menus render and
// wire the look as one section, so a panel gets every look control it has
// from the one place.

import { createPanelFade } from "./panel-fade.js";
import { createPanelInk } from "./panel-ink.js";

// The look of `panel` (null: bound later with attach()), with a fade saved
// under fadeKey and an ink under inkKey, either optional. fade is exposed for
// a table to add its share.
export function createPanelLook(panel, { fadeKey = null, inkKey = null }) {
  const fade = fadeKey ? createPanelFade(panel, { storageKey: fadeKey }) : null;
  const ink = inkKey ? createPanelInk(panel, { storageKey: inkKey }) : null;
  const controls = [fade, ink].filter(Boolean);
  return {
    fade,
    // Whether any control is usable now (a grayed-out Transparency isn't).
    enabled: () => controls.some((c) => !c.disabled?.()),
    attach(el) { controls.forEach((c) => c.attach(el)); },
    // The controls' submenus; "" where the look menus are off (mobile).
    menuHtml: () => controls.map((c) => c.menuHtml()).join(""),
    // Wires what menuHtml() put in `menu`; onChange after any live change.
    wire(menu, opts) { controls.forEach((c) => c.wire(menu, opts)); },
    reset() { controls.forEach((c) => c.reset()); },
    destroy() { controls.forEach((c) => c.destroy()); },
  };
}
