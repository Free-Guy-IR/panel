# Upstream ledger: core-kit

Upstream commits of PasarGuard/core-kit that Free-Guy-IR/core-kit does not carry as an ancestor, a patch-identical copy
or a cherry-pick or `Upstream:` trailer on its main branch, each with a decision. Checked by
`scripts/upstream_forks.py` from the panel's upstream-inventory workflow. Format and rules are the
same as the panel's UPSTREAM_SYNC.md, including `until: YYYY-MM-DD` deadlines.

Checked on 2026-12-22 (UTC): Free-Guy-IR/core-kit main is still 99566c40b04d2a8b18bc1e955e532e1e093ceca1 (the fork's 0.3.5,
pinning @pasarguard/xray-config-kit 0.4.2, with no `mtproto` export), upstream PasarGuard/core-kit main moved to
084aa04765d7298768a912fe4233b9998dc1eb75 (clean merge of PR #1, empty `remerge-diff`), and `upstream/feat/mtproto-kind`
is at ef7ee2bc3c0f98b5fcc5127cbfff03488d8f8724. The earlier head recorded here,
a9cb5ce811aa42b0eff932737373fd8e99b0ceca, is the fork's 0.3.4 pinning 0.4.1 and is now an ancestor of fork main. The
fork carries upstream 0.2.10, 0.2.11 and 0.2.12 in its own 0.3.2, 0.3.3 and 0.3.4 releases and upstream 0.3.0 in its
0.3.5; upstream 0.4.0 adds only the `mtproto` core kind (removed from the fork on 2026-11-10, confirmed 2026-12-02)
and keeps xray-config-kit 0.4.2, so both 0.4.0 commits are waived below and no upstream commit is owed.

The owner rule of 2026-10-14 (port only final upstream releases) applies to this repository. core-kit publishes no
GitHub Release, but it is published on npm: checked at 2026-12-22 01:18 UTC, registry.npmjs.org/@pasarguard/core-kit
reports `dist-tags.latest` 0.4.0, published 2026-12-09T13:30:52Z, with `gitHead`
ef7ee2bc3c0f98b5fcc5127cbfff03488d8f8724 and dependencies `@pasarguard/xray-config-kit` 0.4.2,
`@pasarguard/telemt-config-kit` 0.1.0 and `@pasarguard/wireguard-config-kit` 0.1.0 (previously 0.3.0, published
2026-11-01, checked 2026-11-10). A verified stable npm publication, or the exact upstream commit that publication was
built from, is therefore the eligible source for a port here; an unpublished upstream main commit is not.

## Ported by design

- `583561c75e5355f7ad6639991d3754bd4adbf8be` Carried by fork 159cd5d1748a369568d2cef98c07f1fdfe480046 (release 0.3.2), which moves @pasarguard/xray-config-kit from 0.3.9 to 0.3.10 in package.json and bun.lock with the integrity published on npm. Not carried as written: the version string 0.2.10, because the fork numbers its own releases (0.3.1 to 0.3.2), and the bun.lock context lines, because the fork resolves its sibling kits as file: dependencies.
- `b384e36ce9dbcd9333ba0c53b230db5a2223bfb6` Carried by fork 4c89f1d833b6fc6ba63b4bef0c830f3467da3c54 (release 0.3.3), which moves @pasarguard/xray-config-kit to 0.4.0 in package.json and bun.lock and adds the same prepack script. Not carried as written: the version string 0.2.11 (the fork's line is 0.3.3), the bun.lock context lines (file: sibling kits), and the trailing newline change in package.json.
- `d44a7d1645c5605a0b9b1dbe06d062db599254ba` Carried by fork a9cb5ce811aa42b0eff932737373fd8e99b0ceca (release 0.3.4), which moves @pasarguard/xray-config-kit to 0.4.1 in package.json and bun.lock. Not carried as written: the version string 0.2.12 (the fork's line is 0.3.4), the bun.lock context lines (file: sibling kits), and the removal of the trailing newline in package.json.
- `a6d8d62257ace5d945daf4907bce9a41682085bd` Carried by fork 99566c40b04d2a8b18bc1e955e532e1e093ceca1 (release 0.3.5), which carries the cherry-pick and `Upstream: a6d8d62257ac` trailers for it. Upstream 0.3.0 changes only bun.lock and package.json, and its whole substance is the move of @pasarguard/xray-config-kit from 0.4.1 to 0.4.2: the fork's package.json pins `"@pasarguard/xray-config-kit": "0.4.2"` and its bun.lock resolves `@pasarguard/xray-config-kit@0.4.2` with the same integrity `sha512-v0XkCLQWx4eZV7jkUXSUiQleDvwkQ7c7urmmvtQVFbm4stWirnGxYh0mznl0xKgETYkDKRG7uG/1AnLBD3wMFw==` that upstream's own bun.lock records, which is the hash npm publishes for 0.4.2. The panel consumes it at that version too: `.github/config-kits.lock` pins core-kit 99566c40b04d2a8b18bc1e955e532e1e093ceca1 and dashboard/bun.lock resolves xray-config-kit 0.4.2 with the same integrity, both directly and nested under @pasarguard/core-kit. Not carried as written, so all four of its hunks are flagged: the version string 0.3.0, because the fork numbers its own releases (0.3.4 to 0.3.5); the bun.lock dependency block and the bun.lock entry context, because the fork resolves its sibling kits as file: dependencies and so has five more of them in that block; and the package.json dependency block for the same reason. The fork commit also updates tests/xray-config-kit.test.ts for the 0.4.2 parity data, which upstream 0.3.0 does not touch. security: no, a dependency version bump: xray-config-kit 0.4.2 adds Xray v26.10.31 parity data, drops the pre-release tags from that data, and adds the XDrive s3 service, xhttp h2Params and two TUN fields; an api.osv.dev query for @pasarguard/xray-config-kit 0.4.1 on 2026-11-10 returned no advisory.

## Waived

Re-checked on 2026-12-22 (UTC): `@pasarguard/core-kit@0.4.0` is published on npm (`dist-tags.latest` 0.4.0, published 2026-12-09T13:30:52Z, `gitHead` `ef7ee2bc3c0f98b5fcc5127cbfff03488d8f8724`, dependencies `@pasarguard/xray-config-kit` 0.4.2, `@pasarguard/telemt-config-kit` 0.1.0 and `@pasarguard/wireguard-config-kit` 0.1.0). Because `@pasarguard/xray-config-kit` 0.4.2 is already carried by fork main `99566c40b04d` (0.3.5) and the fork removed MTProto (telemt/mtg) on the owner's order of 2026-11-10 (confirmed 2026-12-02), both commits of 0.4.0 are waived below (upstream `main` `084aa04765d7298768a912fe4233b9998dc1eb75` is a clean merge of PR #1 with an empty `remerge-diff` and needs no row).

- `d8767184433188fcbe949fd2585cd3a912923282` released in npm `@pasarguard/core-kit@0.4.0` (2026-12-09, on `upstream/feat/mtproto-kind` and `upstream/main`; no git tags exist in this repo): `feat: add mtproto core kind backed by telemt-config-kit`. Adds `@pasarguard/telemt-config-kit@0.1.0` to `package.json` and `bun.lock`, adds `src/mtproto-kit.ts`, `src/mtproto.ts`, the `./mtproto` export, registers `mtproto` in `supportedCoreKinds` and `coreKits`, and updates `README.md`, `src/types.ts` and `tests/browser-smoke.test.ts`. Waived: the fork removed MTProto (telemt/mtg) on the owner's order of 2026-11-10 (confirmed 2026-12-02), fork main `99566c40b04d` has no `mtproto` export, and `@pasarguard/xray-config-kit` 0.4.2 is already carried by fork 0.3.5. security: yes owner-decision: 2026-12-22-main-core-kit-mtproto
- `ef7ee2bc3c0f98b5fcc5127cbfff03488d8f8724` released in npm `@pasarguard/core-kit@0.4.0` (2026-12-09, `gitHead` of 0.4.0 on `upstream/feat/mtproto-kind` and `upstream/main`; no git tags exist in this repo): `chore: bump version to 0.4.0`. Changes only `"version"` from `"0.3.0"` to `"0.4.0"` in `package.json`. Waived: the fork numbers its own releases (0.3.5 on fork main `99566c40b04d`), already carries `@pasarguard/xray-config-kit` 0.4.2, and does not take the `mtproto` kind removed by the owner's order of 2026-11-10 (confirmed 2026-12-02). security: no, a version string bump only

## Owner decisions

- `2026-12-22-main-core-kit-mtproto` decided on 2026-12-22: `@pasarguard/core-kit@0.4.0` (published on npm 2026-12-09T13:30:52Z, `gitHead` `ef7ee2bc3c0f98b5fcc5127cbfff03488d8f8724`, checked 2026-12-22 01:18 UTC) carries only the `mtproto` core kind backed by `@pasarguard/telemt-config-kit@0.1.0` (`d8767184433188fcbe949fd2585cd3a912923282`) while keeping `@pasarguard/xray-config-kit` 0.4.2 (already carried by fork main `99566c40b04d`, 0.3.5). The fork removed MTProto (telemt/mtg) on the owner's order of 2026-11-10 (confirmed 2026-12-02), so `d8767184433188fcbe949fd2585cd3a912923282` is waived until re-checked by 2027-01-21. It covers
  `d8767184433188fcbe949fd2585cd3a912923282`
  until: 2027-01-21

## Port queue
