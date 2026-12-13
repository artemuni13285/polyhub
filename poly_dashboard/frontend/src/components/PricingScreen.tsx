import React, { useState } from 'react';
import {
  Check,
  CheckCircle2,
  Crown,
  Layers,
  Play,
  ShieldCheck,
  Sparkles,
  X,
} from 'lucide-react';
import { useI18n } from '../i18n';

interface PlanPrice {
  id: 'start' | 'pro' | 'vip';
  monthlyUsd: number;
  yearlyUsd: number;
}

const PLAN_PRICES: PlanPrice[] = [
  { id: 'start', monthlyUsd: 29, yearlyUsd: 23 },
  { id: 'pro', monthlyUsd: 79, yearlyUsd: 63 },
  { id: 'vip', monthlyUsd: 199, yearlyUsd: 159 },
];

const STEP_ICONS = [Layers, ShieldCheck, Play];

export const PricingScreen: React.FC = () => {
  const { t } = useI18n();
  const [billing, setBilling] = useState<'monthly' | 'yearly'>('monthly');
  const [selectedPlanId, setSelectedPlanId] = useState<'start' | 'pro' | 'vip' | null>(null);
  const [telegramHandle, setTelegramHandle] = useState('');
  const [depositTier, setDepositTier] = useState('$2,000 – $5,000');
  const [submitted, setSubmitted] = useState(false);

  const selectedPlanPrice = selectedPlanId
    ? PLAN_PRICES.find((p) => p.id === selectedPlanId) || null
    : null;
  const selectedPlanText = selectedPlanId ? t.pricing.plans[selectedPlanId] : null;

  const openModal = (id: 'start' | 'pro' | 'vip') => {
    setSelectedPlanId(id);
    setSubmitted(false);
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitted(true);
  };

  return (
    <div className="space-y-8">
      {/* Header & Billing Toggle */}
      <section className="flex flex-col md:flex-row md:items-end justify-between gap-4">
        <div className="space-y-1.5">
          <div className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-semibold bg-blue-500/15 text-blue-700 dark:text-sky-300 border border-blue-400/30">
            <Crown size={13} />
            <span>{t.pricing.currentDemoBadge}</span>
          </div>
          <h2 className="text-2xl sm:text-3xl font-bold tracking-tight text-slate-900 dark:text-white">
            {t.pricing.heroTitle}
          </h2>
          <p className="text-sm text-slate-600 dark:text-slate-300/85">
            {t.pricing.heroSubtitle}
          </p>
        </div>

        <div className="inline-flex items-center p-1 rounded-2xl glass-card self-start md:self-auto text-xs">
          <button
            type="button"
            onClick={() => setBilling('monthly')}
            className={`px-4 py-2 rounded-xl font-semibold transition-all focus:outline-none ${
              billing === 'monthly'
                ? 'bg-blue-600 text-white shadow-sm'
                : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
            }`}
          >
            {t.pricing.monthly}
          </button>
          <button
            type="button"
            onClick={() => setBilling('yearly')}
            className={`px-4 py-2 rounded-xl font-semibold transition-all flex items-center gap-1.5 focus:outline-none ${
              billing === 'yearly'
                ? 'bg-blue-600 text-white shadow-sm'
                : 'text-slate-600 dark:text-slate-300 hover:text-slate-900 dark:hover:text-white'
            }`}
          >
            <span>{t.pricing.yearly}</span>
            <span className="px-1.5 py-0.5 rounded-md text-[10px] bg-emerald-500/20 text-emerald-700 dark:text-emerald-300">
              −20%
            </span>
          </button>
        </div>
      </section>

      {/* 3 Glass Pricing Cards */}
      <section className="grid grid-cols-1 lg:grid-cols-3 gap-6 items-stretch">
        {PLAN_PRICES.map((plan) => {
          const text = t.pricing.plans[plan.id];
          const price = billing === 'yearly' ? plan.yearlyUsd : plan.monthlyUsd;
          const isPro = plan.id === 'pro';

          return (
            <div
              key={plan.id}
              className={`glass-card glass-card-hover p-6 sm:p-7 flex flex-col justify-between ${
                isPro
                  ? 'ring-1 ring-blue-400/55 dark:ring-sky-400/50 shadow-[0_26px_58px_-18px_rgba(79,70,229,0.5)]'
                  : ''
              }`}
            >
              <div>
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <h3 className="text-lg font-bold text-slate-900 dark:text-white">
                      {text.name}
                    </h3>
                    <p className="text-xs text-slate-500 dark:text-slate-300/80 mt-0.5">
                      {text.tagline}
                    </p>
                  </div>
                  {isPro && (
                    <span className="inline-flex items-center gap-1 px-2.5 py-1 rounded-full text-[11px] font-semibold bg-gradient-to-r from-sky-500 via-blue-600 to-fuchsia-600 text-white shadow-sm shrink-0">
                      <Sparkles size={11} />
                      {t.pricing.recommended}
                    </span>
                  )}
                </div>

                <div className="mt-6 flex items-baseline gap-1.5 tabular-nums flex-wrap">
                  <span className="text-4xl font-bold tracking-tight text-slate-900 dark:text-white">
                    ${price}
                  </span>
                  <span className="text-xs text-slate-500 dark:text-slate-300/80">
                    {t.pricing.perMonth} {billing === 'yearly' ? t.pricing.billedYearly : ''}
                  </span>
                </div>

                <ul className="mt-6 space-y-3 text-[13px] text-slate-700 dark:text-slate-200">
                  {text.features.map((feat) => (
                    <li key={feat} className="flex items-start gap-2.5">
                      <span
                        className={`mt-0.5 h-5 w-5 rounded-full flex items-center justify-center shrink-0 ${
                          isPro
                            ? 'bg-blue-500/20 text-blue-600 dark:text-sky-400'
                            : 'bg-emerald-500/15 text-emerald-600 dark:text-emerald-400'
                        }`}
                      >
                        <Check size={12} strokeWidth={2.5} />
                      </span>
                      <span className="leading-snug">{feat}</span>
                    </li>
                  ))}
                </ul>
              </div>

              <div className="mt-7 pt-5 border-t border-slate-200/60 dark:border-white/10">
                <button
                  type="button"
                  onClick={() => openModal(plan.id)}
                  className={`w-full py-2.5 px-4 rounded-xl text-xs font-semibold transition-all focus:outline-none ${
                    isPro
                      ? 'bg-gradient-to-r from-sky-500 via-blue-600 to-indigo-600 hover:from-sky-400 hover:to-indigo-500 text-white shadow-[0_10px_28px_-6px_rgba(59,130,246,0.6)]'
                      : 'glass-control text-slate-900 dark:text-white'
                  }`}
                >
                  {text.cta}
                </button>
              </div>
            </div>
          );
        })}
      </section>

      {/* How to Connect in 3 Steps */}
      <section className="glass-card p-6 sm:p-7 space-y-5">
        <div>
          <h3 className="text-base font-bold text-slate-900 dark:text-white">
            {t.pricing.stepsTitle}
          </h3>
          <p className="text-xs text-slate-500 dark:text-slate-300/80 mt-1">
            {t.pricing.stepsSubtitle}
          </p>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-5">
          {t.pricing.steps.map((st, idx) => {
            const Icon = STEP_ICONS[idx] || Layers;
            return (
              <div
                key={st.title}
                className="p-5 rounded-2xl bg-slate-100/70 dark:bg-white/[0.035] border border-slate-200/80 dark:border-white/[0.08] space-y-3"
              >
                <div className="flex items-center justify-between">
                  <div className="h-10 w-10 rounded-xl bg-blue-500/15 border border-blue-400/30 text-blue-600 dark:text-sky-400 flex items-center justify-center">
                    <Icon size={18} />
                  </div>
                  <span className="tabular-nums text-xs font-bold text-slate-400 dark:text-slate-500">
                    0{idx + 1}
                  </span>
                </div>
                <div className="text-sm font-bold text-slate-900 dark:text-white">
                  {st.title}
                </div>
                <p className="text-xs text-slate-600 dark:text-slate-300 leading-relaxed">
                  {st.text}
                </p>
              </div>
            );
          })}
        </div>
      </section>

      {/* Interactive Subscription Request Modal */}
      {selectedPlanPrice && selectedPlanText && (
        <div className="!mt-0 fixed inset-0 z-[100] flex items-center justify-center p-4 bg-slate-950/75 backdrop-blur-md">
          <div
            role="dialog"
            aria-modal="true"
            className="glass-card w-full max-w-md p-6 shadow-2xl space-y-5"
          >
            <div className="flex items-start justify-between gap-3">
              <div>
                <h3 className="text-base font-bold text-slate-900 dark:text-white">
                  {t.pricing.modalTitle} «{selectedPlanText.name}»
                </h3>
                <p className="text-xs text-slate-500 dark:text-slate-300/80 mt-0.5 tabular-nums">
                  ${billing === 'yearly' ? selectedPlanPrice.yearlyUsd : selectedPlanPrice.monthlyUsd}{' '}
                  {t.pricing.perMonth} · {selectedPlanText.tagline}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setSelectedPlanId(null)}
                className="p-1.5 rounded-lg text-slate-400 hover:text-slate-700 dark:hover:text-white focus:outline-none"
              >
                <X size={16} />
              </button>
            </div>

            {submitted ? (
              <div className="py-4 text-center space-y-3">
                <div className="h-12 w-12 mx-auto rounded-2xl bg-emerald-500/15 border border-emerald-400/30 text-emerald-500 flex items-center justify-center">
                  <CheckCircle2 size={24} />
                </div>
                <div className="text-sm font-bold text-slate-900 dark:text-white">
                  {t.pricing.modalSavedTitle}
                </div>
                <p className="text-xs text-slate-500 dark:text-slate-300 leading-relaxed">
                  <strong>{selectedPlanText.name}</strong> ({depositTier}) — {t.pricing.modalSavedText}
                </p>
                <button
                  type="button"
                  onClick={() => setSelectedPlanId(null)}
                  className="mt-2 px-5 py-2 rounded-xl text-xs font-semibold bg-blue-600 hover:bg-blue-500 text-white"
                >
                  {t.pricing.modalDone}
                </button>
              </div>
            ) : (
              <form onSubmit={handleSubmit} className="space-y-4 text-xs">
                <div>
                  <label className="block font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                    {t.pricing.depositLabel}
                  </label>
                  <div className="grid grid-cols-3 gap-2">
                    {['< $2,000', '$2,000 – $5,000', '$10,000+'].map((opt) => (
                      <button
                        key={opt}
                        type="button"
                        onClick={() => setDepositTier(opt)}
                        className={`py-2 px-2 rounded-xl font-medium border transition-all ${
                          depositTier === opt
                            ? 'bg-blue-500/20 border-blue-400/50 text-blue-700 dark:text-sky-300'
                            : 'bg-slate-100/70 dark:bg-white/[0.05] border-slate-200/80 dark:border-white/10 text-slate-600 dark:text-slate-300'
                        }`}
                      >
                        {opt}
                      </button>
                    ))}
                  </div>
                </div>

                <div>
                  <label className="block font-medium text-slate-700 dark:text-slate-200 mb-1.5">
                    {t.pricing.telegramLabel}
                  </label>
                  <input
                    type="text"
                    required
                    value={telegramHandle}
                    onChange={(e) => setTelegramHandle(e.target.value)}
                    placeholder="@username"
                    className="glass-input w-full px-3.5 py-2.5 rounded-xl text-slate-900 dark:text-white placeholder:text-slate-400 dark:placeholder:text-slate-500"
                  />
                </div>

                <div className="pt-2 flex items-center justify-end gap-2.5">
                  <button
                    type="button"
                    onClick={() => setSelectedPlanId(null)}
                    className="px-4 py-2 rounded-xl font-medium bg-slate-200/70 dark:bg-white/[0.08] text-slate-700 dark:text-slate-200"
                  >
                    {t.pricing.cancel}
                  </button>
                  <button
                    type="submit"
                    className="px-5 py-2 rounded-xl font-semibold bg-gradient-to-r from-sky-500 to-blue-600 hover:from-sky-400 hover:to-blue-500 text-white shadow-md"
                  >
                    {t.pricing.submit}
                  </button>
                </div>
              </form>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
