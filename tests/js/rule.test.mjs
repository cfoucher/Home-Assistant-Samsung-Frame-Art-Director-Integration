// The card parses rules exactly like rules.py, and follows the rule entity.

import assert from "node:assert/strict";
import test from "node:test";

import { loadCard } from "./helpers.mjs";

function parser(known) {
  const { Card } = loadCard();
  const card = new Card();
  card._config = {};
  card._index = { items: [], tags: [...known].map((tag) => ({ tag, count: 1 })) };
  return (rule) =>
    card._parseRule(rule).map((g) => ({
      include: [...g.inc],
      exclude: [...g.exc],
      favorite: g.fav,
      favorite_excluded: g.favExc,
    }));
}

function group(include, exclude = [], favorite = false, favorite_excluded = false) {
  return { include, exclude, favorite, favorite_excluded };
}

// The cases of tests/test_rules.py, plus the longest-join edge cases.
const PARITY = [
  ["black-and-white+portrait", ["black-and-white", "portrait"], [group(["black-and-white", "portrait"])]],
  ["christmas-neon-puppy", ["christmas", "neon", "puppy"], [group(["christmas"], ["neon", "puppy"])]],
  ["sci-fi-neon", ["sci-fi", "neon"], [group(["sci-fi"], ["neon"])]],
  ["winter, favorites", ["winter"], [group(["winter"]), group([], [], true)]],
  ["-neon", ["neon"], [group([], ["neon"])]],
  ["  ", [], []],
  ["winter-neon, favorites", ["winter", "neon"], [group(["winter"], ["neon"]), group([], [], true)]],
  ["winter-favourites", ["winter"], [group(["winter"], [], false, true)]],
  ["winter-neon", ["winter", "neon"], [group(["winter"], ["neon"])]],
  ["  Snowy   Peaks + PORTRAIT ", [], [group(["snowy peaks", "portrait"])]],
  ["black-and-white-neon", ["black-and-white", "neon"], [group(["black-and-white"], ["neon"])]],
  ["black-and-white", ["black-and", "black-and-white"], [group(["black-and-white"])]],
  ["Sci-Fi+faves", ["sci-fi"], [group(["sci-fi"], [], true)]],
  ["a-b-c", ["a"], [group(["a"], ["b", "c"])]],
];

test("rule parser parity", () => {
  for (const [rule, known, expected] of PARITY) {
    assert.deepEqual(parser(known)(rule), expected, rule);
  }
});

test("rule matching parity", () => {
  const { Card } = loadCard();
  const card = new Card();
  card._config = {};
  card._index = { items: [], tags: [{ tag: "winter", count: 1 }, { tag: "neon", count: 1 }] };
  const matches = (rule, tags, fav) =>
    card._parseRule(rule).some((g) => card._groupMatches(g, tags, fav));

  assert.equal(matches("winter, favorites", ["summer"], true), true);
  assert.equal(matches("winter, favorites", ["summer"], false), false);
  assert.equal(matches("winter-favourites", ["winter"], false), true);
  assert.equal(matches("winter-favourites", ["winter"], true), false);
  assert.equal(matches("winter-neon", ["winter"], false), true);
  assert.equal(matches("winter-neon", ["winter", "neon"], false), false);
});

test("apply rejects an exclude-only group like validate_groups", async () => {
  const { Card } = loadCard();
  const card = new Card();
  card._config = {};
  card._render = () => {};
  card._index = { items: [], tags: [{ tag: "neon", count: 1 }] };
  card._groups = card._parseRule("-neon");

  await card._applyBuilder();

  assert.equal(card._applyError, "Group 1 needs at least one + tag or favorites.");
});

// Ported from the v40 harness: the first sighting of the rule never triggers a
// refresh; a later outside edit does, and reloads the builder's selection.
function guardCard() {
  const { Card } = loadCard();
  const card = new Card();
  card._config = { title: "Frame Curator" };
  card._frame = { entry_id: "entryA", media_player: "media_player.living_room_frame" };
  card._entities = { rotation_rule: "text.living_room_frame_rotation_rule" };
  card._index = { items: [], tags: [], frame: { playlist: [], favorites: [] } };
  const counts = { rendered: 0, ensured: 0, scheduled: 0 };
  card._render = () => { counts.rendered += 1; };
  card._ensureSelection = () => { counts.ensured += 1; };
  card._scheduleRefresh = () => { counts.scheduled += 1; };
  card._load = async () => {};
  return { card, counts };
}

const ruleHass = (state) => ({
  states: state === undefined ? {} : { "text.living_room_frame_rotation_rule": { state } },
  entities: {},
  callWS: async () => [],
  callService: async () => ({}),
});

test("first rule sighting does not refresh", () => {
  const { card, counts } = guardCard();
  card.hass = ruleHass("a");
  assert.equal(counts.scheduled, 0);
  assert.equal(card._lastRule, "a");
});

test("outside rule edit with builder open reloads the selection", () => {
  const { card, counts } = guardCard();
  card.hass = ruleHass("a");
  card._builder = true;
  card._builderLoaded = true;
  card.hass = ruleHass("a, b");
  assert.equal(counts.scheduled, 1);
  assert.equal(counts.ensured, 1);
  assert.equal(card._builderLoaded, false);
});

test("rule entity appearing late is a first sighting", () => {
  const { card, counts } = guardCard();
  card._builder = true;
  card.hass = ruleHass(undefined);
  assert.equal(card._lastRule, null);
  card.hass = ruleHass("a");
  assert.equal(card._lastRule, "a");
  assert.equal(counts.scheduled, 0);
});

test("the card's own write does not refresh twice", () => {
  const { card, counts } = guardCard();
  card.hass = ruleHass("a");
  card._lastWrittenRule = "b";
  card.hass = ruleHass("b");
  assert.equal(counts.scheduled, 0);
});
