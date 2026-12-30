# Rectangle area

Use the Node release in `.node-version` and the public CLI declared in
`toolchain.json`. Run its published UglifyJS entrypoint `bin/uglifyjs`
under Node. Minify `area.cjs` with compression and identifier mangling,
writing `min.cjs` to scratch. The package and its release are project
requirements.

Run `area.test.cjs` with Node's built-in test runner. Keep the TAP log
and JUnit XML. The suite exercises both the ordinary source and the
minified scratch artifact.
