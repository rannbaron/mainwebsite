# Local Hugo Blox migration

This is a separate preview copy of `/home/rann/src/Dukewebsite`.
The Hugo source is published through the duke-source branch of rannbaron/mainwebsite.
The original configuration, theme, overrides, generated output, and deployment
scripts are retained in `.legacy-migration/`. The original source folder is unchanged.

## Preview and build

Requires Hugo 0.170.1, Go, Node.js >=22, and npm. Dart Sass is not required.

```bash
cd /home/rann/src/Dukewebsite
npm ci
npm run dev
```

Open http://localhost:8911/duke/ . To choose a different port, run
`bash preview.sh --port 8912 --baseURL http://localhost:8912/duke/`.

`npm run build` or `bash update.sh` builds only into `public-modern/`.
These scripts do not push, rsync, connect to VPN, or publish.

## Migration details

- Official HugoBlox Kit `modules/blox` is pinned in go.mod/go.sum to
  `v0.12.1-0.20260527025414-68cbf3353012` (upstream commit 68cbf3353012).
- Bootstrap/Sass was replaced with the modern Tailwind CSS 4 pipeline.
- Tailwind is the only added compiler permitted by Hugo's executable allowlist;
  the Node permission sandbox remains enabled. Sass is absent from the allowlist.
- npm versions are locked in package-lock.json.
- Preserved yellow navbar (#fcee0a), pink links (#ff003c), original B612/Jura
  fonts, circular portrait, two-column biography, project list, and wide striped tables.
- Original fonts are self-hosted in static/fonts, with their OFL license files.
- Custom homepage blocks live in layouts/_partials/hbx/blocks/duke-*.
- Legacy shortcode implementations were moved to layouts/_shortcodes.
- Course Markdown and all original static files are preserved, including Spring
  2027 dates and Worksheet 6-1's February 15 due date.
- The author profile has a modern data/authors/admin.yaml representation.
- Tag URLs and the old author URL are preserved, including legacy page/1 aliases.
- The image renderer handles the site's existing static/ image paths.
- Homepage teaching copy and historical course details were retained verbatim;
  this migration does not revise old course links, contact details, or teaching prose.

## Verification

Built using Hugo 0.170.1 with a PATH that excludes Dart Sass. No build warnings
or errors. Compared all original generated page routes, course table row counts,
source course Markdown, and original static assets. Inspected homepage and 106L
syllabus in a browser. Desktop appearance is close; this is not a pixel-identical
conversion, and modern archive and author layouts follow Hugo Blox defaults.

## Before publishing later

Review this local preview, choose the eventual base URL/deployment target, and
review root-relative resource links for that hosting location. Reconfigure
publishing explicitly; the old deployment script is archived, not active.

## Deployment destination

The production baseURL is `https://rannbar-on.com/duke/`. Legacy
`https://sites.math.duke.edu/~rann/` links and root-relative course/PDF/image
links now resolve under `/duke/`. Local previews use the same subpath.
Fonts use paths relative to the generated CSS. GitHub publishing is configured by .github/workflows/publish-duke.yml.

## Publishing updates

This folder tracks `origin/duke-source` in
`git@github.com:rannbaron/mainwebsite.git`. The main branch contains the
complete published website; do not merge the source branch into main.

```bash
cd /home/rann/src/Dukewebsite
git add content static assets config layouts data
git commit -m "Update Duke course materials"
git push
```

A push builds Hugo with Tailwind, commits only generated `duke/` output to
`main`, then explicitly dispatches the existing GitHub Pages deployment.
Other website sections are preserved. No cross-repository credentials or
extra secrets are required.

Use `npm run dev` for the local preview at http://localhost:8911/duke/ .
The source revision of the live build is recorded at
https://rannbar-on.com/duke/deployment.json .

Publishing overlays current output while retaining historical assets and compatibility paths that are not generated from the current source.

## Canonical working folder and update command

The migrated site now lives at `/home/rann/src/Dukewebsite`. The previous
folder was removed after verifying a separate legacy archive backup at
`/home/rann/src/Dukewebsite-legacy-backup-2026-12-01.tar.gz`.
The `.legacy-migration/` archive is also retained inside this working folder.

Run `./update.sh` (or the existing `updatewebsite` alias) to build using
`npm run build`, commit source changes, and push to `origin/duke-source`.
An optional first argument supplies the commit message. GitHub Actions then
publishes `/duke/`. Build failures stop the script before committing or pushing.
