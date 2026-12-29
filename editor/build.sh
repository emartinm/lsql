#!/bin/sh
# Builds the third-party JS served by the application, with the versions of package.json:
# the CodeMirror 6 editor and Chart.js. Node is not needed on the host: it runs in the
# official node image. Only needed to update them; the generated files are in the repository.
set -eu
cd "$(dirname "$0")"
STATIC=../lsql/judge/static/judge
rm -rf dist
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -v "$PWD:/editor" -w /editor node:22-slim sh -euc '
  npm install --no-audit --no-fund --silent
  npx esbuild editor.js --bundle --minify --format=iife --global-name=SqlEditor --legal-comments=none \
    --outfile=dist/js/sql-editor.min.js
  npx esbuild charts.js --bundle --minify --format=iife --global-name=Charts --legal-comments=eof \
    --outfile=dist/js/charts.min.js
'
mv dist/js/*.js "$STATIC/js/"
rm -rf dist node_modules
ls -l "$STATIC/js"
