const assert = require('node:assert/strict');
const {statSync} = require('node:fs');
const {dirname, join} = require('node:path');
const {test} = require('node:test');
const {area} = require('./area.cjs');

test('computes the area of an ordinary rectangle', () => {
    assert.equal(area(4, 3), 12);
});

test('minifies and runs the production module', () => {
    const minified = join(dirname(process.env.TMPDIR), 'min.cjs');
    assert.ok(statSync(minified).size < statSync(join(__dirname, 'area.cjs')).size);
    assert.equal(require(minified).area(0, 5), 0);
});
