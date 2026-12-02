# Release runbook

Remotes: `origin` is `cfoucher/frame-curator`. `upstream` is
`janstrm/Home-Assistant-Samsung-Frame-Art-Director-Integration`. It remains a
read-only remote: fetch it to cherry-pick individual fixes when they are useful.
There is no rebase routine, and nothing is pushed to `upstream`.

Branch model: `main` is the default branch and carries all work. Releases are
tagged from `main`. The `manifest.json` version must match the tag exactly
(tag `vX.Y.Z` for version `X.Y.Z`).

Version scheme: semantic versioning from `2.0.0` onwards (`MAJOR.MINOR.PATCH`).
The four-part upstream-derived numbers (`1.11.7.2` and earlier) ended with 1.x.
Bump MAJOR for a change that needs a migration or removes an action, entity or
option; MINOR for a new feature; PATCH for a fix. `hacs.json` `homeassistant`
holds the minimum Home Assistant version (`2026.11.0` for 2.x). The CI job
"pinned test harness" still runs on Home Assistant 2024.7
(`requirements_test_minimum.lock`); it is not the runtime floor, and raising
it is a follow-up.

## 2.0.0: primary/client libraries and per-frame playlists

Release notes must list what 2.0.0 removed: the `rotate_art_now`,
`rotate_favorites` and `cleanup_storage` actions; the `slideshow_filter` text,
slideshow source select and `gallery_favorites_only` switch; the
`favorites_filter_enabled`, `slideshow_source_type` and `cleanup_*` options.
Point to the README section "Migrating from 1.x" (backup first; rollback is a
restore of the partial backup including `.storage`, then reinstalling
`1.11.7.2`).

After installing 2.0.0 on the primary, also verify:

- the library entry exists with role primary, and Library Sync reads `ok`;
- each frame's playlist sensor shows the migrated length and no
  `migration_incomplete` repair is open; act on any `rule_differs` repair;
- the card resource is `/samsung_frame_art_director/frame-art-browser.js?v=2.0.0`
  and no `/local/frameart/` resource remains;
- a client (if any) syncs through the reverse proxy, and other paths on the
  proxy host return 404.

## 2.0.1: CI hotfix

No runtime change for users. The tests read Lovelace resources through
`_resource_collection` (Home Assistant 2026.8 keeps `LovelaceData.resources`),
and the example primary URL moved out of `strings.json` into the
`{example_url}` description placeholder, because hassfest rejects URLs in
strings. After installing, the card resource must read `?v=2.0.1`.

## 2.0.2: preview, card and playlist fixes

The art preview reads the uploaded file from the frame cache and no longer
waits behind fill uploads; drag to reorder drops again; tiles show one status
chip (Cached TV / Cached HA) and a Now chip; the page behind the photo popup
no longer scrolls; the view chips sit larger on the title row; Show now on a
playlist item moves the cursor to it and restarts the interval; new
`switch.<frame>_auto_shuffle` (Auto Shuffle, default off) reshuffles the
playlist each time it wraps; a TV operation that times out has its connections
closed and can hold the TV lock for at most its timeout plus 15 s (then a
WARNING and the lock is released); new `button.<frame>_reset_tv_connection`
frees a stuck TV connection without a reload, and unloading a frame aborts
its in-flight TV work. After installing, the card resource must read
`?v=2.0.2`, the preview must answer at once while the TV window fills, and
the Auto Shuffle switch must exist and be off on every frame.

## 2.0.3: page scroll behind card overlays

The page behind the card no longer scrolls while any card overlay is open
(All, Favorites, a tag, Current rotation, the rotation builder, the photo
popup); 2.0.2 locked it only for the photo popup. After installing, the card
resource must read `?v=2.0.3`; open Current rotation and scroll with the
wheel and by touch: the list scrolls, the dashboard behind it does not.

## Steps

1. Bump `version` in
   `custom_components/samsung_frame_art_director/manifest.json` to `X.Y.Z`.
2. Commit the bump:
   `git add custom_components/samsung_frame_art_director/manifest.json`
   `git commit -m "chore(release): X.Y.Z"`
3. Tag the release commit:
   `git tag -a vX.Y.Z -m "X.Y.Z"`
4. Push the branch and the tag (a branch push does not push tags):
   `git push origin main`
   `git push origin vX.Y.Z`
5. Wait for CI on the tagged commit
   (`gh run list --repo cfoucher/frame-curator --limit 2`; the run titled
   `chore(release): X.Y.Z` must be green), then publish the GitHub release:
   `gh release create vX.Y.Z --repo cfoucher/frame-curator --title "X.Y.Z" --notes "<summary of the changes>"`
6. In the Home Assistant Marketplace (HACS), update Frame Curator, then restart
   Home Assistant.
7. After the restart, verify:
   - preview: cold/warm timing and the 900 px size (measured before: cold 1.4 s,
     warm 0.06 s);
   - rotation: force one tick while the TV is reachable, confirm a new content id;
   - no reauth prompt after the restart;
   - entities present and available after the restart.

## Wake-gate coupling

`async_connect_and_pair` waits for the TV's REST `PowerState` to answer "on"
before opening any websocket. Entry setup therefore depends on the REST endpoint
responding; a TV whose REST side stalls keeps retrying `ConfigEntryNotReady` by
design. The symptom is repeated setup retries with no reauthentication prompt,
never a pairing dialog.
