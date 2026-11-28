# Rebase runbook

Remotes: `upstream` is `janstrm/Home-Assistant-Samsung-Frame-Art-Director-Integration`;
`origin` is your fork, `cfoucher/Home-Assistant-Samsung-Frame-Art-Director-Integration`.

Branch model: `main` mirrors upstream exactly and only ever fast-forwards; `local`
carries our commits and is rebased onto `main` at each release. The GitHub default
branch is `local`. Rebases rewrite `local`, so force-pushes there are expected.

Releases are tagged from `local` using a four-part version scheme: the base is the
upstream release the branch sits on, the last part is the local release number.
`v1.11.7.1`, then `v1.11.7.2`, and after a rebase onto upstream `v1.11.8`,
`v1.11.8.1`. The `manifest.json` version must match the tag exactly.

## Steps

1. `git fetch upstream --tags`
2. `git checkout main && git merge --ff-only upstream/main && git push origin main`
3. `git checkout local && git rebase main`
4. Resolve conflicts (expected hotspots: `api.py` preview and wake areas,
   `image.py`, `__init__.py` slideshow, `media_player.py`), then
   `git push --force-with-lease origin local`.

   Wake-gate coupling: `async_connect_and_pair` waits for the TV's REST
   `PowerState` to answer "on" before opening any websocket. That means entry
   setup depends on the REST endpoint responding; a TV whose REST side stalls
   keeps retrying `ConfigEntryNotReady` by design — the symptom is repeated
   setup retries with no reauthentication prompt, never a pairing dialog.
5. Bump `manifest.json` to `<upstream>.<n>`, then:
   `git add custom_components/samsung_frame_art_director/manifest.json`
   `git commit -m "chore(release): <version>"`
   `git push origin local`
6. Tag and push the tag (a branch push does not push tags):
   `git tag -a v<version> -m "<version>"`
   `git push origin v<version>`
7. Wait for CI on the tagged commit
   (`gh run list --repo cfoucher/Home-Assistant-Samsung-Frame-Art-Director-Integration --limit 2`
   — the run titled `chore(release): <version>` must be green), then publish the
   release:
   `gh release create v<version> --repo cfoucher/Home-Assistant-Samsung-Frame-Art-Director-Integration --title "<version>" --notes "<summary of the changes>"`
8. In Marketplace, update the fork entry; restart Home Assistant.
9. On the box, after the restart, verify:
   - preview: cold/warm timing and the 900 px size (measured before: cold 1.4 s,
     warm 0.06 s);
   - rotation: force one tick while the TV is reachable, confirm a new content id;
   - no reauth prompt after the restart;
   - entities present and available after the restart.
