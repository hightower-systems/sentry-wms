// Export only scalar cells. Never serialize a nested API record by accident.
export function csvCell(value, quoteText = false) {
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  if (typeof value !== 'string') return '';
  const text = /^(?:[\t\r\n]|\s*[=+@-])/.test(value) ? "'" + value : value;
  return quoteText || /[",\r\n]/.test(text) || text !== value
    ? `"${text.replace(/"/g, '""')}"`
    : text;
}

export const csvRow = (values) => values.map((value) => csvCell(value)).join(',');
