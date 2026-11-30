---
name: Sync a package
about: Index a package's new releases (`taro publish` opens this for you)
title: "sync: github.com/OWNER/REPO"
---

Replace `OWNER/REPO` in the title with the package's repository, in lowercase.

The sync bot reads the repository's tags, indexes each new release that passes
its checks, applies `yank/<tag>` tags, and closes this issue with the result.
