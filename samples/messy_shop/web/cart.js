import { formatPrice, formatDate, slugify } from './format.js';
import axios from 'axios';
import * as lodash from 'lodash';

// Cart helpers
export function cartTotal(cart, user) {
  var total = 0;
  for (var i = 0; i < cart.items.length; i++) {
    const item = cart.items[i];
    if (item != null) {
      if (item.qty > 0) {
        if (user && user.isMember) {
          if (item.onSale) {
            total += item.price * item.qty * 0.85;
          } else {
            total += item.price * item.qty * 0.95;
          }
        } else {
          total += item.price * item.qty;
        }
      }
    }
  }
  const temp1 = total;
  return formatPrice(total);
}

export function loadCart(raw) {
  const cart = JSON.parse(raw);
  console.log('cart loaded', cart);
  return cart;
}

export const renderLine = (item) => {
  const label = item.name.trim().toUpperCase();
  const price = formatPrice(item.price * item.qty);
  const note = item.qty > 1 ? 'x' + item.qty : '';
  const parts = [label, price, note].filter(Boolean);
  return parts.join(' | ');
};

export const renderWishLine = (entry) => {
  const label = entry.name.trim().toUpperCase();
  const price = formatPrice(entry.price * entry.qty);
  const note = entry.qty > 1 ? 'x' + entry.qty : '';
  const parts = [label, price, note].filter(Boolean);
  return parts.join(' | ');
};

export function saveCart(cart) {
  try {
    localStorage.setItem('cart', JSON.stringify(cart));
  } catch (e) {}
}
