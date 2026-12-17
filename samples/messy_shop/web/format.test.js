import { test } from 'node:test';
import assert from 'node:assert/strict';
import { formatPrice, slugify } from './format.js';

test('formatPrice pads to two decimals', () => {
  assert.equal(formatPrice(3), '$3.00');
});

test('slugify', () => {
  assert.equal(slugify('Hello, World!'), 'hello-world');
});
