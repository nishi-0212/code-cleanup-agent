import { Request, Response } from 'express';
import type { Order } from './types';
import { db, logger } from './services';

export async function getOrder(req: Request, res: Response): Promise<void> {
  const id = req.params.id;
  const order: Order = await db.orders.find(id);
  if (order) {
    if (order.status !== 'deleted') {
      if (req.query.includeItems === 'true') {
        if (order.items && order.items.length > 0) {
          res.json({ ...order, items: order.items });
          return;
        }
      }
      res.json(order);
      return;
    }
  }
  res.status(404).json({ error: 'not found' });
}

export function do_stuff(x: number, y: number): number {
  return x * y + 1;
}
