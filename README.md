# Taro package index

The public index of Taro packages. `taro` clones this repository and resolves
version requirements on indexed packages from it. Package source stays in each
package's own repository; the index only records which tagged commits are
releases.

The design is in [`docs/design/package-index.md`](https://github.com/Mantton/Taro/blob/main/docs/design/package-index.md)
in the Taro repository.

## Publishing

In the package's repository, set `version` in `package.toml`, tag that commit
(`git tag v1.2.0`), push the tag, and run `taro publish`. It checks the release
and opens a `sync: github.com/<owner>/<repo>` issue here, which runs the sync
bot. Pushing tags to the repository is the only authority needed.

To yank a version, push a tag `yank/<its release tag>`, such as
`yank/v1.2.0`, and run `taro publish --sync`; deleting the tag and syncing
again unyanks it.

## Layout

One file per package at its name, for example `github.com/acme/http.json`.
Each line is one released version:

```json
{"schema":1,"version":"1.2.0","tag":"v1.2.0","commit":"<40 hex>","tree_hash":"tree1:<hex>","deps":[{"name":"github.com/acme/io","req":"^0.3","alias":"io"}],"repo_id":123,"yanked":false}
```

Lines are append-only. The only field that ever changes is `yanked`. The
`repo_id` is the GitHub repository's ID when the package was first published;
if the name later points at another repository, the package is frozen until a
maintainer repairs it.

## Maintenance

- `.github/workflows/sync.yml` drains sync issues with `taro-index-sync`, built
  from a pinned Taro commit (`TARO_REV`). It runs when a sync issue opens and
  every 30 minutes, which retries requests a failure left open. GitHub turns
  schedules off after 60 days without repository activity; re-enable the
  workflow if that happens (issue-triggered runs still drain everything).
- `.github/workflows/check.yml` checks every pull request and push. Package
  files come only from the sync bot, so a pull request that adds or changes
  one fails the check; merging a deliberate repair means overriding it. A push
  to `main` must keep lines append-only (only `yanked` changes) and never
  remove a package file.
- The bot pushes to `main` with the workflow token. If `main` is ever
  protected by more than the no-deletion and no-force-push rules, give the
  workflow a bypass, or every sync fails.
- Bumping `TARO_REV` (in both workflows) updates the bot.

### Takedowns

`blocked.txt` at the root lists packages and versions the bot must not
serve. Each line is a package name, which freezes the package (nothing is
added, yanked or unyanked), or a name and a version, which keeps that version
yanked and never indexes it. `#` starts a comment.

```text
# reason, link
github.com/acme/http 1.2.0
github.com/evil/pkg
```

The next sync of the package applies it. Published lines are never removed,
so a blocked version stays readable by lockfiles that already pin it.
