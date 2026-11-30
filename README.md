# Taro package index

The public index of Taro packages. `taro` clones this repository and resolves
SemVer requests for indexed packages from it. Package source stays in each
package's own repository; the index only records which tagged commits are
releases.

The design is in [`docs/design/package-index.md`](https://github.com/Mantton/Taro/blob/main/docs/design/package-index.md)
in the Taro repository.

## Layout

One file per package at its name, for example `github.com/acme/http.json`.
Each line is one released version:

```json
{"schema":1,"version":"1.2.0","tag":"v1.2.0","commit":"<40 hex>","tree_hash":"tree1:<hex>","deps":[{"name":"github.com/acme/io","req":"^0.3","alias":"io"}],"repo_id":123,"yanked":false}
```

Lines are append-only. The only field that ever changes is `yanked`.

## Publishing

Not open yet. Publishing will be through `taro publish`, which opens a sync
request that a bot verifies against the package's tags. Until then, packages
resolve directly from Git.
