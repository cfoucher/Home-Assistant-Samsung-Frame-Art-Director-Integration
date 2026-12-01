# Release runbook

Remotes: `origin` is `cfoucher/frame-curator`. `upstream` is
`janstrm/Home-Assistant-Samsung-Frame-Art-Director-Integration`. It remains a
read-only remote: fetch it to cherry-pick individual fixes when they are useful.
There is no rebase routine, and nothing is pushed to `upstream`.

Branch model: `main` is the default branch and carries all work. Releases are
tagged from `main`. The `manifest.json` version must match the tag exactly
(tag `vX.Y.Z` for version `X.Y.Z`).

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
