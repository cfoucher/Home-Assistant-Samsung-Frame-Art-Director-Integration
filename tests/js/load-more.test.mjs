// 2.0.5 bug: "Show more" did nothing on All (live 2.0.4, 1881 items).
// Sized like the live library; a real click is delegated through _onClick.

import assert from "node:assert/strict";
import test from "node:test";

import { FRAME_A, frameRegistry, makeHass, makeIndex, mountCard } from "./helpers.mjs";

function library(count, tagEvery = 0) {
  const items = [];
  for (let i = 0; i < count; i += 1) {
    const tags = tagEvery && i % tagEvery === 0 ? ["sea"] : ["land"];
    items.push({ id: `img${String(i).padStart(4, "0")}.jpg`, title: `img${i}`, tags, processed_at: `2026-01-01T00:00:${String(i % 60).padStart(2, "0")}` });
  }
  return items;
}

async function card(items, playlist = []) {
  const a = frameRegistry(FRAME_A, "living_room_frame", "devA");
  const hass = makeHass({
    display: a.display,
    full: a.full,
    indexes: { entryA: makeIndex("entryA", { items, frame: { playlist, cursor: 0, favorites: [] } }) },
  });
  const { card: c } = await mountCard(hass);
  return c;
}

// A click on a button inside the viewer panel, delegated through the shadow root.
function click(c, act, dataset = {}) {
  const button = { dataset: { act, ...dataset } };
  const target = {
    closest: (s) => (s === "button[data-act]" ? button : null),
    classList: { contains: () => false },
    dataset: {},
  };
  c.shadowRoot.dispatch("click", { target });
}

const tileCount = (c) => (c.shadowRoot.innerHTML.match(/<div class="tile[ "]/g) || []).length;
const moreLeft = (c) => {
  const m = /data-act="more"[^>]*>Show more \((\d+) left\)/.exec(c.shadowRoot.innerHTML);
  return m ? Number(m[1]) : null;
};

test("All with 1881 items: each Show more click shows more tiles until all are shown", async () => {
  const c = await card(library(1881));
  click(c, "all");
  const first = tileCount(c);
  assert.ok(first > 0 && first < 1881, `first page ${first}`);
  assert.equal(moreLeft(c), 1881 - first);
  let before = first;
  let clicks = 0;
  while (moreLeft(c) !== null && clicks < 100) {
    click(c, "more");
    clicks += 1;
    const now = tileCount(c);
    assert.ok(now > before, `click ${clicks}: ${before} -> ${now} tiles`);
    before = now;
  }
  assert.equal(tileCount(c), 1881, "every item reachable");
});

test("a tag view of 224 items pages to the end", async () => {
  const c = await card(library(1881, 8)); // 236 "sea" items
  click(c, "tag", { tag: "sea" });
  let clicks = 0;
  while (moreLeft(c) !== null && clicks < 20) {
    const before = tileCount(c);
    click(c, "more");
    clicks += 1;
    assert.ok(tileCount(c) > before);
  }
  assert.equal(tileCount(c), 236);
});

test("Current rotation (paged by the same counter) pages to the end", async () => {
  const items = library(400);
  const c = await card(items, items.map((i) => i.id));
  click(c, "rotation");
  let clicks = 0;
  while (moreLeft(c) !== null && clicks < 20) {
    const before = tileCount(c);
    click(c, "more");
    clicks += 1;
    assert.ok(tileCount(c) > before);
  }
  assert.equal(tileCount(c), 400);
});
