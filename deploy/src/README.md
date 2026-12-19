# Modular Frontend Sources

`deploy/site.js` and `deploy/site.css` are distributed as single files for zero extra HTTP roundtrips.

Edit the small focused, independently testable source modules instead of editing the bundled files directly:

- `deploy/src/js/*.mjs` — genuine ES Modules (`import`/`export`, centralized `appState`, tested natively in Node via `tests/frontend/site-modules.test.mjs`) → bundled into `deploy/site.js`
- `deploy/src/css/*.css` — 12 architectural CSS layers with a single consolidated `:root` token block and brace validation → bundled into `deploy/site.css`
- `deploy/src/js/latex.mjs` and `deploy/src/js/latex-boot.mjs` also build the standalone `deploy/latex-boot.js`. Register new JavaScript and CSS sources in `tools/build_assets.py`.
- The official CLI now lives in its own repository: `https://github.com/Goldbach-Proofs/goldbach-proofs-cli`

After editing any module, run:

```bash
python3 tools/build_assets.py
```

`sh ops/check.sh` runs `python3 tools/build_assets.py --check`, `node --check`, Node ES Module tests, and Python unit tests to ensure bundled outputs never drift from modular sources.
