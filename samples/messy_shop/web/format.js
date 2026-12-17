export function formatPrice(value) {
  return '$' + Number(value).toFixed(2);
}

export function formatDate(d) {
  return new Date(d).toISOString().slice(0, 10);
}

export function slugify(text) {
  return text.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/(^-|-$)/g, '');
}
