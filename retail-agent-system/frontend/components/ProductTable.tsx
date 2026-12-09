'use client';

import { useState } from 'react';
import { Pencil, Check, X } from 'lucide-react';
import { updateProduct } from '@/lib/api';

export interface Product {
  id: number;
  name: string;
  sku: string;
  category: string;
  price: number;
  cost_price: number;
  quantity: number;
  reorder_level: number;
  supplier: string;
}

interface Props {
  products: Product[];
  loading?: boolean;
  onUpdated?: () => void;
}

export default function ProductTable({ products, loading, onUpdated }: Props) {
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editCost, setEditCost] = useState('');
  const [editPrice, setEditPrice] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  if (loading) {
    return (
      <div className="flex items-center justify-center h-40 text-ash-500 text-sm">
        Loading products...
      </div>
    );
  }

  if (products.length === 0) {
    return (
      <div className="flex items-center justify-center h-40 text-ash-500 text-sm">
        No products found.
      </div>
    );
  }

  const startEdit = (p: Product) => {
    setEditingId(p.id);
    setEditCost(String(p.cost_price));
    setEditPrice(String(p.price));
    setError('');
  };

  const cancelEdit = () => {
    setEditingId(null);
    setError('');
  };

  const saveEdit = async (p: Product) => {
    const costVal = Number(editCost);
    const priceVal = Number(editPrice);
    if (!Number.isFinite(costVal) || !Number.isFinite(priceVal) || costVal <= 0 || priceVal <= 0) {
      setError('Both cost price and selling price must be greater than zero.');
      return;
    }
    if (priceVal < costVal) {
      setError('Selling price cannot be below cost price.');
      return;
    }
    setSaving(true);
    setError('');
    try {
      await updateProduct(p.id, { cost_price: costVal, price: priceVal });
      setEditingId(null);
      onUpdated?.();
    } catch (err: any) {
      setError(err?.response?.data?.detail || 'Failed to update prices.');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div>
      {error && (
        <div className="mb-4 rounded-lg bg-red-50 border border-red-200 px-4 py-2.5 text-xs text-red-700">
          {error}
        </div>
      )}
      <div className="overflow-x-auto">
        <table className="min-w-full text-sm">
          <thead>
            <tr className="border-b border-ash-100 text-left text-xs uppercase text-ash-600 font-semibold">
              <th className="pb-3 pr-4">Name</th>
              <th className="pb-3 pr-4">SKU</th>
              <th className="pb-3 pr-4">Category</th>
              <th className="pb-3 pr-4 text-right">Cost Price (Rs.)</th>
              <th className="pb-3 pr-4 text-right">Selling Price (Rs.)</th>
              <th className="pb-3 pr-4 text-right">Margin</th>
              <th className="pb-3 pr-4 text-right">Stock</th>
              <th className="pb-3 pr-4 text-right">Reorder</th>
              {onUpdated && <th className="pb-3 text-right">Edit</th>}
            </tr>
          </thead>
          <tbody className="divide-y divide-ash-100">
            {products.map((p) => {
              const isEditing = editingId === p.id;
              const marginPct = p.price > 0 ? ((p.price - p.cost_price) / p.price) * 100 : 0;
              const marginClass =
                marginPct >= 25
                  ? 'bg-emerald-50 text-emerald-700'
                  : marginPct >= 15
                    ? 'bg-amber-50 text-amber-700'
                    : 'bg-red-50 text-red-700';

              return (
                <tr key={p.id} className="hover:bg-ash-50 transition-colors">
                  <td className="py-3 pr-4 font-medium text-ash-900">{p.name}</td>
                  <td className="py-3 pr-4 text-ash-600 font-mono text-xs">{p.sku}</td>
                  <td className="py-3 pr-4">
                    <span className="inline-flex px-2 py-0.5 rounded-full text-xs bg-brand-50 text-brand-700">
                      {p.category}
                    </span>
                  </td>
                  <td className="py-3 pr-4 text-right text-ash-600">
                    {isEditing ? (
                      <input
                        type="number"
                        min="1"
                        step="0.01"
                        value={editCost}
                        onChange={(e) => setEditCost(e.target.value)}
                        className="w-24 px-2 py-1 text-right text-xs bg-surface text-ash-900 border border-brand-300 rounded focus:outline-none focus:ring-1 focus:ring-brand-500"
                        aria-label="Cost Price"
                      />
                    ) : (
                      (p.cost_price ?? 0).toLocaleString()
                    )}
                  </td>
                  <td className="py-3 pr-4 text-right font-medium text-ash-800">
                    {isEditing ? (
                      <input
                        type="number"
                        min="1"
                        step="0.01"
                        value={editPrice}
                        onChange={(e) => setEditPrice(e.target.value)}
                        className="w-24 px-2 py-1 text-right text-xs bg-surface text-ash-900 border border-brand-300 rounded focus:outline-none focus:ring-1 focus:ring-brand-500"
                        aria-label="Selling Price"
                      />
                    ) : (
                      p.price.toLocaleString()
                    )}
                  </td>
                  <td className="py-3 pr-4 text-right">
                    <span className={`inline-flex px-2 py-0.5 rounded-full text-xs font-medium ${marginClass}`}>
                      {marginPct.toFixed(1)}%
                    </span>
                  </td>
                  <td className="py-3 pr-4 text-right">
                    <span
                      className={`font-semibold ${
                        p.quantity <= p.reorder_level ? 'text-red-700' : 'text-emerald-700'
                      }`}
                    >
                      {p.quantity}
                    </span>
                  </td>
                  <td className="py-3 pr-4 text-right text-ash-600">{p.reorder_level}</td>
                  {onUpdated && (
                    <td className="py-3 text-right">
                      {isEditing ? (
                        <div className="inline-flex items-center gap-1">
                          <button
                            onClick={() => saveEdit(p)}
                            disabled={saving}
                            title="Save prices"
                            className="p-1 text-emerald-700 hover:bg-emerald-50 rounded disabled:opacity-40"
                          >
                            <Check className="w-4 h-4" />
                          </button>
                          <button
                            onClick={cancelEdit}
                            disabled={saving}
                            title="Cancel"
                            className="p-1 text-ash-500 hover:bg-ash-100 rounded disabled:opacity-40"
                          >
                            <X className="w-4 h-4" />
                          </button>
                        </div>
                      ) : (
                        <button
                          onClick={() => startEdit(p)}
                          title="Edit cost & selling price"
                          className="p-1 text-ash-500 hover:text-brand-700 hover:bg-brand-50 rounded transition-colors"
                        >
                          <Pencil className="w-3.5 h-3.5" />
                        </button>
                      )}
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
