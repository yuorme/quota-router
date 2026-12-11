# Vendored: uPlot

- Package: [uPlot](https://github.com/leeoniya/uPlot) 1.6.32 (npm `uplot@1.6.32`, published 2025-03-14)
- License: MIT, see `LICENSE` in this directory (copied from the package)
- Files, fetched unmodified from `https://cdn.jsdelivr.net/npm/uplot@1.6.32/`:

| File | Source path | SHA-256 |
| --- | --- | --- |
| `uPlot.iife.min.js` | `dist/uPlot.iife.min.js` | `19c8d4c6ad88929a79f4ae49d6f7161566dfd0ba3d15cc495e974f787eb78f1f` |
| `uPlot.min.css` | `dist/uPlot.min.css` | `df630c6a8d6f8eeaff264b50f73ce5b114f646ffd9a0bb74f049b0a00135fa04` |
| `LICENSE` | `LICENSE` | `8f989229699b4fe2f1a0432d0e9edc338a8a911e250e2d1b01ecd770a5f5b1bd` |

uPlot builds its DOM with `createElement` and sets styles through the CSSOM, so it runs under the page's
`style-src 'self'` Content-Security-Policy. To upgrade, replace the three files from the new version's `dist/` and
update this table.
