# Rebase runbook

This fork (`cfoucher/Home-Assistant-Samsung-Frame-Art-Director-Integration`) tracks
upstream (`janstrm/Home-Assistant-Samsung-Frame-Art-Director-Integration`) with a
branch model: `main` mirrors upstream exactly and only ever fast-forwards; `local`
carries our commits and is rebased onto `main` at each release. The GitHub default
branch is `local`.

Releases are tagged from `local` using a four-part version scheme: the base is the
upstream release the branch sits on, the last part is the local release number.
`v1.11.7.1`, then `v1.11.7.2`, and after a rebase onto upstream `v1.11.8`,
`v1.11.8.1`. The `manifest.json` version must match the tag exactly.

## Steps

1. `git fetch upstream --tags`
2. `git checkout main && git merge --ff-only upstream/main && git push origin main`
3. `git checkout local && git rebase main`
4. Resolve conflicts (expected hotspots: `api.py` preview and wake areas,
   `image.py`, `__init__.py` slideshow, `media_player.py`).
5. Wait for CI on `local`; run the box checks (see the design spec's
   "Verification on the box" section).
6. Bump the manifest, tag `<upstream>.<n>`, push, publish the release.
7. In Marketplace, update the fork entry; restart Home Assistant.
