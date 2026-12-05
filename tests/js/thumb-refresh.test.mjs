// 2.1.1: a view left open for longer than the signed thumbnail lifetime
// (index.py SIGN_EXPIRY, 12 h) gets the new URLs from the next index refresh.
// _patchView updated badges and feet but never the <img src>, so every tile
// kept an expired URL until the view was closed.

import assert from "node:assert/strict";
import test from "node:test";

import { FRAME_A, flush, frameRegistry, makeHass, makeIndex, mountCard } from "./helpers.mjs";

const N = 6;

function library(sig) {
  const items = [];
  for (let i = 0; i < N; i += 1) {
    const id = `img${i}.jpg`;
    items.push({ id, title: `img${i}`, tags: ["sea"], thumb: `/thumb/${id}?authSig=${sig}` });
  }
  return items;
}

// A fake DOM for the open viewer; each tile has an <img> with attributes.
function fakeDom(c) {
  const dom = { tiles: [], scroll: { scrollTop: 0 } };
  const parse = () => {
    const html = c.shadowRoot.innerHTML;
    const re = /<div class="(tile[^"]*)" data-id="([^"]+)"[^>]*>\s*<img([^>]*)>/g;
    dom.tiles = [...html.matchAll(re)].map(([, cls, id, imgAttrs]) => {
      const head = { innerHTML: "" };
      const foot = { innerHTML: "" };
      const attrs = {};
      for (const [, k, v] of imgAttrs.matchAll(/([\w-]+)="([^"]*)"/g)) attrs[k] = v.replaceAll("&amp;", "&");
      const writes = [];
      const img = {
        attrs,
        writes,
        getAttribute: (k) => (k in attrs ? attrs[k] : null),
        setAttribute: (k, v) => { attrs[k] = String(v); writes.push(k); },
        get src() { return attrs.src; },
        set src(v) { attrs.src = String(v); writes.push("src"); },
      };
      const classes = new Set(cls.split(" "));
      return {
        dataset: { id },
        classList: { toggle: (k, on) => (on ? classes.add(k) : classes.delete(k)), contains: (k) => classes.has(k) },
        querySelector: (s) => (s === ".thead" ? head : s === ".tfoot" ? foot : s === "img" || s === "img.thumb" ? img : null),
        img,
      };
    });
  };
  const map = {
    ".panel.viewer .grid": { insertAdjacentHTML() {} },
    ".panel.viewer .scroll": dom.scroll,
  };
  c.shadowRoot.querySelector = (s) => map[s] || null;
  c.shadowRoot.querySelectorAll = (s) => (s === ".panel.viewer .grid .tile" ? dom.tiles : []);
  return { dom, parse };
}

async function setup(view) {
  let sig = "one";
  const frame = { playlist: library("x").map((i) => i.id), cursor: 0, favorites: [], on_tv: [] };
  const a = frameRegistry(FRAME_A, "living_room_frame", "devA");
  const hass = makeHass({
    display: a.display,
    full: a.full,
    indexes: { entryA: () => JSON.parse(JSON.stringify(makeIndex("entryA", { items: library(sig), frame }))) },
  });
  const { card: c } = await mountCard(hass);
  const { dom, parse } = fakeDom(c);
  c._onClick({ target: { closest: (s) => (s === "button[data-act]" ? { dataset: { act: view } } : null), classList: { contains: () => false }, dataset: {} } });
  c._visible = N;
  c._render();
  parse();
  assert.equal(dom.tiles.length, N);
  let renders = 0;
  const render = c._render.bind(c);
  c._render = () => { renders += 1; render(); };
  return { c, dom, renders: () => renders, resign: (s) => { sig = s; } };
}

for (const view of ["all", "rotation"]) {
  test(`${view}: the patch targets the thumbnail <img class="thumb">, not the first <img> in the tile`, async () => {
    const { c, dom, resign } = await setup(view);
    assert.ok(dom.tiles.every((t) => /(^|\s)thumb(\s|$)/.test(t.img.attrs.class || "")), "the thumbnail carries class thumb");
    // Another image ahead of the thumbnail (a badge icon, say).
    for (const t of dom.tiles) {
      const decoy = { attrs: { src: "/icon.svg" }, getAttribute: (k) => decoy.attrs[k] ?? null, setAttribute: (k, v) => { decoy.attrs[k] = v; } };
      const query = t.querySelector;
      t.decoy = decoy;
      t.querySelector = (s) => (s === "img" ? decoy : s === "img.thumb" ? t.img : query(s));
    }
    resign("two");
    await c._load();
    await flush();
    for (const t of dom.tiles) {
      assert.equal(t.decoy.attrs.src, "/icon.svg", "the other image is left alone");
      assert.equal(t.img.attrs.src, `/thumb/${t.dataset.id}?authSig=two`);
    }
  });

  test(`${view}: an index refresh with re-signed thumbnails updates each tile's img src in place`, async () => {
    const { c, dom, renders, resign } = await setup(view);
    assert.ok(dom.tiles.every((t) => t.img.attrs.src.endsWith("?authSig=one")), "first signature");
    resign("two");
    await c._load();
    await flush();
    assert.equal(renders(), 0, "patched, not re-rendered");
    for (const t of dom.tiles) {
      assert.equal(t.img.attrs.src, `/thumb/${t.dataset.id}?authSig=two`, t.dataset.id);
    }
  });

  test(`${view}: an unchanged thumbnail URL is not written again (no reload)`, async () => {
    const { c, dom } = await setup(view);
    await c._load();
    await flush();
    assert.ok(dom.tiles.every((t) => t.img.writes.length === 0));
  });
}
