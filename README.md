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

To yank a version, push a tag `yank/v1.2.0` and run `taro publish --sync`;
deleting the tag and syncing again unyanks it.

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
  from a pinned Taro commit (`TARO_REV`).
- `.github/workflows/check.yml` checks every push and pull request: files
  clients can read, mode `100644`, append-only lines.
- Bumping `TARO_REV` (in both workflows) updates the bot.
