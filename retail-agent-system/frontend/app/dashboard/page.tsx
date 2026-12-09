'use client';

import { useEffect, useState } from 'react';
import { getKpis } from '@/lib/api';
import KpiCard from '@/components/KpiCard';
import AlertBanner from '@/components/AlertBanner';
import { Package, AlertTriangle, TrendingUp, DollarSign, BarChart3, Wallet, RefreshCw } from 'lucide-react';

interface KpiData {
  total_products: number;
  low_stock_alerts: number;
  inventory_cost_value_pkr?: number;
  inventory_retail_value_pkr?: number;
  monthly_revenue_pkr: number;
  weekly_revenue_pkr: number;
  top_categories: { category: string; revenue: number }[];
}

export default function DashboardPage() {
  const [kpis, setKpis] = useState<KpiData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = () => {
    setLoading(true);
    setError('');
    getKpis()
      .then((r) => setKpis(r.data))
      .catch(() => setError('Failed to load dashboard data.'))
      .finally(() => setLoading(false));
  };

  useEffect(() => { load(); }, []);

  return (
    <div className="p-8">
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-2xl font-bold text-ash-800">Dashboard</h1>
          <p className="text-sm text-ash-600 mt-1">
            Real-time overview of your retail store
          </p>
        </div>
        <button
          onClick={load}
          className="flex items-center gap-2 text-sm text-ash-600 hover:text-ash-800 transition-colors"
        >
          <RefreshCw className="w-4 h-4" />
          Refresh
        </button>
      </div>

      <AlertBanner />

      {error && (
        <div className="bg-red-50 border border-red-200 text-red-700 rounded-lg px-4 py-3 text-sm mb-6">
          {error}
        </div>
      )}

      {loading ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4">
          {[...Array(5)].map((_, i) => (
            <div key={i} className="bg-ash-100 rounded-xl h-28 animate-pulse" />
          ))}
        </div>
      ) : kpis ? (
        <>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4 mb-8">
            <KpiCard
              title="Total Products"
              value={kpis.total_products}
              subtitle="Active SKUs"
              icon={<Package className="w-5 h-5" />}
              color="brand"
            />
            <KpiCard
              title="Low Stock Alerts"
              value={kpis.low_stock_alerts}
              subtitle="Need reorder"
              icon={<AlertTriangle className="w-5 h-5" />}
              color={kpis.low_stock_alerts > 0 ? 'amber' : 'emerald'}
            />
            <KpiCard
              title="Inventory Cost Value"
              value={`Rs. ${(kpis.inventory_cost_value_pkr || 0).toLocaleString()}`}
              subtitle={`Retail: Rs. ${(kpis.inventory_retail_value_pkr || 0).toLocaleString()}`}
              icon={<Wallet className="w-5 h-5" />}
              color="brand"
            />
            <KpiCard
              title="Monthly Revenue"
              value={`Rs. ${(kpis.monthly_revenue_pkr || 0).toLocaleString()}`}
              subtitle="This month"
              icon={<DollarSign className="w-5 h-5" />}
              color="emerald"
            />
            <KpiCard
              title="Weekly Revenue"
              value={`Rs. ${(kpis.weekly_revenue_pkr || 0).toLocaleString()}`}
              subtitle="Last 7 days"
              icon={<TrendingUp className="w-5 h-5" />}
              color="brand"
            />
          </div>

          {kpis.top_categories && kpis.top_categories.length > 0 && (
            <div className="bg-white rounded-xl border border-ash-200 p-6">
              <div className="flex items-center gap-2 mb-4">
                <BarChart3 className="w-5 h-5 text-brand-700" />
                <h2 className="text-base font-semibold text-ash-800">
                  Top Categories by Revenue
                </h2>
              </div>
              <div className="space-y-3">
                {kpis.top_categories.map((cat, i) => {
                  const max = kpis.top_categories[0]?.revenue || 1;
                  const pct = Math.round((cat.revenue / max) * 100);
                  return (
                    <div key={i}>
                      <div className="flex justify-between text-sm mb-1">
                        <span className="text-ash-700 font-medium">{cat.category}</span>
                        <span className="text-ash-600">
                          Rs. {cat.revenue.toLocaleString()}
                        </span>
                      </div>
                      <div className="bg-ash-100 rounded-full h-2">
                        <div
                          className="bg-brand-600 h-2 rounded-full transition-all"
                          style={{ width: `${pct}%` }}
                        />
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </>
      ) : null}
    </div>
  );
}
