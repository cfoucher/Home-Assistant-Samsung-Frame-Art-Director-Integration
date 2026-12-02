// Every card overlay (viewer, builder, photo popup) keeps the page behind it
// still: the document is locked, and wheel/touch scrolling that would leak
// out of an overlay is stopped.

import assert from "node:assert/strict";
import test from "node:test";

import { FRAME_A, frameRegistry, makeHass, makeIndex, mountCard } from "./helpers.mjs";

async function card() {
  const a = frameRegistry(FRAME_A, "living_room_frame", "devA");
  const hass = makeHass({ display: a.display, full: a.full, indexes: { entryA: makeIndex("entryA") } });
  const mounted = await mountCard(hass);
  const { documentElement: html, body } = mounted.env.document;
  html.style.overflow = "auto";
  body.style.overflow = "";
  return { c: mounted.card, html, body };
}

function act(c, name, dataset = {}) {
  c._onClick({
    target: {
      closest: (s) => (s === "button[data-act]" ? { dataset: { act: name, ...dataset } } : null),
      classList: { contains: () => false },
      dataset: {},
    },
  });
}

function tileClick(c, id) {
  c._onClick({
    target: {
      closest: (s) => (s === ".tile" ? { dataset: { id } } : null),
      classList: { contains: () => false },
      dataset: {},
    },
  });
}

test("the Current rotation view locks the page; closing it unlocks", async () => {
  const { c, html, body } = await card();
  act(c, "rotation");
  assert.equal(html.style.overflow, "hidden");
  assert.equal(body.style.overflow, "hidden");
  act(c, "close-panel");
  assert.equal(html.style.overflow, "auto");
  assert.equal(body.style.overflow, "");
});

test("viewer, then photo popup: closing the popup stays locked; closing the viewer unlocks", async () => {
  const { c, html } = await card();
  act(c, "all");
  tileClick(c, "a.jpg");
  assert.equal(html.style.overflow, "hidden");
  act(c, "close-light");
  assert.equal(html.style.overflow, "hidden", "the viewer is still open");
  act(c, "close-panel");
  assert.equal(html.style.overflow, "auto");
});

test("the builder locks the page; disconnect with it open unlocks", async () => {
  const { c, html } = await card();
  act(c, "builder");
  assert.equal(html.style.overflow, "hidden");
  act(c, "close-builder");
  assert.equal(html.style.overflow, "auto");
  act(c, "builder");
  c.disconnectedCallback();
  assert.equal(html.style.overflow, "auto");
});

// A minimal element tree: overlay > panel > scroll > tile.
function el(classes, parent, box = {}) {
  return {
    classList: { contains: (k) => classes.includes(k) },
    parentElement: parent,
    scrollTop: 0,
    scrollHeight: 100,
    clientHeight: 100,
    ...box,
  };
}

function wheel(c, target, deltaY) {
  const event = {
    target,
    deltaY,
    defaultPrevented: false,
    preventDefault() {
      this.defaultPrevented = true;
    },
  };
  c.shadowRoot.dispatch("wheel", event);
  return event.defaultPrevented;
}

function tree() {
  const overlay = el(["overlay"], null);
  const panel = el(["panel", "viewer"], overlay);
  const scroll = el(["scroll"], panel, { scrollTop: 0, scrollHeight: 1000, clientHeight: 400 });
  const tile = el(["tile"], scroll);
  return { overlay, panel, scroll, tile };
}

test("wheel on the backdrop is prevented", async () => {
  const { c } = await card();
  const { overlay } = tree();
  assert.equal(wheel(c, overlay, 40), true);
  assert.equal(wheel(c, overlay, -40), true);
});

test("wheel inside a panel that can still scroll is not prevented", async () => {
  const { c } = await card();
  const { scroll, tile } = tree();
  scroll.scrollTop = 200;
  assert.equal(wheel(c, tile, 40), false);
  assert.equal(wheel(c, tile, -40), false);
});

test("wheel at the panel's edge is prevented in that direction only", async () => {
  const { c } = await card();
  const { scroll, tile } = tree();
  scroll.scrollTop = 0;
  assert.equal(wheel(c, tile, -40), true, "at the top, scrolling up would leak");
  assert.equal(wheel(c, tile, 40), false);
  scroll.scrollTop = 600; // 600 + 400 = 1000: at the bottom
  assert.equal(wheel(c, tile, 40), true, "at the bottom, scrolling down would leak");
  assert.equal(wheel(c, tile, -40), false);
});

test("touch drag follows the same rule; events outside overlays are left alone", async () => {
  const { c } = await card();
  const { scroll, tile } = tree();
  const touch = (type, y, target = tile) => {
    const event = {
      target,
      touches: [{ clientY: y }],
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
    };
    c.shadowRoot.dispatch(type, event);
    return event.defaultPrevented;
  };
  scroll.scrollTop = 0;
  touch("touchstart", 300);
  // Finger moves down: content would scroll up, past the top.
  assert.equal(touch("touchmove", 340), true);
  touch("touchstart", 300);
  assert.equal(touch("touchmove", 260), false);

  const outside = el(["tile"], el(["grid"], null));
  assert.equal(wheel(c, outside, 40), false);
});
