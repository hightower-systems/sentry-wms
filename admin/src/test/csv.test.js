import { expect, it } from 'vitest';
import { csvCell, csvRow } from '../utils/csv.js';

it('keeps numbers numeric and quotes CSV delimiters and embedded lines', () => {
  expect(csvRow(['SKU,1', 'two"quotes', 'a\rb', 'c\nd', -3, 0, null]))
    .toBe('"SKU,1","two""quotes","a\rb","c\nd",-3,0,');
});

it.each(['=note', '+note', '-note', '@note', '  =note', '\tnote', '\rnote', '\nnote'])(
  'treats spreadsheet-sensitive text as literal text', (text) => {
    expect(csvCell(text)).toBe('"' + "'" + text + '"');
  }
);

it('omits nested values including arrays of unselected fields', () => {
  expect(csvRow(['allowed', { token: 'fixture' }, ['fixture']])).toBe('allowed,,');
});
