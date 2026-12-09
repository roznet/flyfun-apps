/**
 * Escape a value for interpolation into HTML (element content or a quoted
 * attribute). Use it for every value that reaches innerHTML or a Leaflet
 * popup/tooltip string: those render HTML, and payload fields (e.g. from a
 * /v/<key> visualization link) are not trusted.
 */
export function escapeHtml(value: unknown): string {
  if (value === null || value === undefined) {
    return '';
  }
  return String(value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
